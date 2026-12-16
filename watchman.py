#!/usr/bin/env python3
"""Watchman — the one thing that tells Anthony when something needs him.

Reads what already exists on this Mac (the heartbeat ledger, launchd, local
services, git state) and sends ONE phone notification when something is wrong.
Silence means everything is fine.

Installs nothing new. Its only AI use is the optional CLI sign-in probe
(cli_signins in config.json), a tiny prompt per CLI per run. The phone channel is its own
ntfy topic, kept in config/notify.json (chmod 600, gitignored) so the topic
never lands in this repo's history.

    python3 watchman.py                # check, notify if needed
    python3 watchman.py --dry-run      # check and print, never notify or save state
    python3 watchman.py --report       # print the full report even when all is well
    python3 watchman.py --test-notify  # send one real test push, then exit
    python3 watchman.py --disk-only --beacon  # 10-minute run: disk check, then
                                              # relay changed jobs to the cloud monitor
"""
from __future__ import annotations

import argparse
import http.client
import json
import plistlib
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import manifest as mf

HOME = Path.home()

# launchd starts jobs with a near-empty PATH; the CLI probes resolve their own.
CLI_PROBE_PATH = ":".join(
    [
        str(HOME / ".local/bin"),
        "/usr/local/bin",
        "/opt/homebrew/bin",
        "/usr/bin",
        "/bin",
    ]
)
ROOT = Path(__file__).resolve().parent
CONFIG = json.loads((ROOT / "config.json").read_text())
# What should report and how often: one manifest for the Mac and the cloud
# monitor (config/expected.json, documented in docs/HEARTBEAT-SCHEMA.md).
MANIFEST = mf.load_manifest()
STATE_FILE = ROOT / "data" / "state.json"
DISK_STATE_FILE = ROOT / "data" / "disk-state.json"
REPORT_FILE = ROOT / "data" / "last-report.txt"
DISK_VOLUME = Path("/System/Volumes/Data")
HEARTBEATS = HOME / "Automation" / "heartbeats.jsonl"
HEARTBEAT_ARCHIVE_DIR = Path(
    CONFIG.get("heartbeat_archive_dir", HOME / ".claude" / "backups" / "watchman-heartbeats")
).expanduser()
LAUNCH_AGENTS = HOME / "Library" / "LaunchAgents"
NOTIFY_CONFIG = ROOT / "config" / "notify.json"
# Cloud monitor settings (beat URL, Mac token, healthchecks ping URL). chmod
# 600 and git-ignored, the same pattern as notify.json; the committed template
# is config/ops.example.json. Missing means the beacon logs one line and sends
# nothing.
OPS_CONFIG = ROOT / "config" / "ops.json"
BEACON_STATE_FILE = ROOT / "data" / "beacon-state.json"
FLEET_STATUS_OUT = Path(
    CONFIG.get("fleet_status_out", HOME / "Automation" / "fleet-status.watchman.json")
).expanduser()
UID = os.getuid()  # 501 on Anthony's Mac

NOW = datetime.now(timezone.utc)


# ---------------------------------------------------------------- utilities


def run(cmd: list[str], cwd: Path | None = None, timeout: int = 20) -> str:
    """Run a command and return stdout, or '' on any failure."""
    try:
        p = subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout
        )
        return p.stdout
    except (subprocess.SubprocessError, OSError):
        return ""


def parse_ts(raw: str) -> datetime | None:
    """Parse every timestamp shape found in the heartbeat ledger.

    The ledger genuinely contains three: '2026-07-26 15:32:23' (local),
    '2026-07-22T14:30:07.503715+00:00', and '2026-07-18T07:29:29Z'.
    """
    if not raw:
        return None
    text = raw.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.astimezone().astimezone(timezone.utc)


def age_hours(dt: datetime) -> float:
    return (NOW - dt).total_seconds() / 3600.0


def humanize(hours: float) -> str:
    if hours < 1:
        return f"{int(hours * 60)} minutes"
    if hours < 48:
        return f"{hours:.0f} hours"
    return f"{hours / 24:.0f} days"


def launchctl_info(label: str) -> dict:
    """runs / last exit code / state for a LaunchAgent, or {} if not loaded."""
    out = run(["launchctl", "print", f"gui/{UID}/{label}"])
    if not out:
        return {}
    info: dict = {"loaded": True}
    for key, pattern in (
        ("state", r"^\s*state = (\S+)"),
        ("runs", r"^\s*runs = (\d+)"),
        ("last_exit", r"^\s*last exit code = (\S+)"),
        ("pid", r"^\s*pid = (\d+)"),
    ):
        m = re.search(pattern, out, re.M)
        if m:
            info[key] = m.group(1)
    return info


def uptime_minutes(pid: str) -> float:
    """How long this process has been up, in minutes. -1 if it isn't running."""
    out = run(["ps", "-o", "etime=", "-p", str(pid)]).strip()
    if not out:
        return -1.0
    # etime is [[dd-]hh:]mm:ss
    days, _, rest = out.partition("-")
    if not rest:
        days, rest = "0", days
    parts = [float(p) for p in rest.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0.0)
    hours, minutes, seconds = parts
    return float(days) * 1440 + hours * 60 + minutes + seconds / 60


# ------------------------------------------------------------------ checks


def record_status(d: dict) -> str:
    """One of start, ok, warn, fail for any record shape in the ledger.

    The ledger mixes {ok: bool}, {status: "ok"} strings, {ok: null, status:
    "ok"} (om-reporting-base-ingest) and {ok: true, status: "attention"} (the
    audit's findings). "attention" and "warn" mean the run happened with a
    degraded optional leg: a digest item, never a page.
    """
    ok = d.get("ok")
    status = d.get("status")
    if status == "start":
        return "start"
    if status in ("attention", "warn") and ok is not False:
        return "warn"
    if ok is True:
        return "ok"
    if ok is False:
        return "fail"
    return "ok" if status == "ok" else "fail"


def heartbeat_history(limit: int = 10) -> dict[str, list[dict]]:
    """The newest `limit` records per job across retained and current ledgers,
    oldest first. Each is {ts, status, ok, detail, line}."""
    history: dict[str, list[dict]] = {}
    archives = sorted(HEARTBEAT_ARCHIVE_DIR.glob(f"{HEARTBEATS.stem}-*.jsonl"))
    for ledger in [*archives, HEARTBEATS]:
        if not ledger.exists():
            continue
        for line in ledger.read_text(errors="replace").splitlines():
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(d, dict):
                continue
            job = d.get("job")
            if not job or not isinstance(job, str):
                continue
            # format A: {"job","ts","ok"}   format B: {"job","timestamp","status"}
            ts = parse_ts(str(d.get("ts") or d.get("timestamp") or ""))
            if ts is None:
                continue
            status = record_status(d)
            detail = d.get("detail")
            history.setdefault(job, []).append({
                "ts": ts,
                "status": status,
                "ok": status in ("ok", "warn"),
                "detail": detail if isinstance(detail, str) else "",
                "line": line,
            })
    for job, records in history.items():
        # Rotation carries each job's last line into the fresh ledger, so the
        # same record can appear twice; keep one copy per (ts, line).
        unique = {(r["ts"], r["line"]): r for r in records}
        history[job] = sorted(unique.values(), key=lambda r: r["ts"])[-limit:]
    return history


def latest_heartbeat_records() -> dict[str, dict]:
    """Latest full record per job across current and retained ledgers."""
    return {job: records[-1] for job, records in heartbeat_history(limit=1).items()}


def fail_streak(records: list[dict]) -> int:
    """How many of the newest records in a row are failures."""
    streak = 0
    for record in reversed(records):
        if record["status"] != "fail":
            break
        streak += 1
    return streak


def read_heartbeats() -> dict[str, dict]:
    """Latest health per job, normalising every record format in the ledgers."""
    out: dict[str, dict] = {}
    for job, records in heartbeat_history().items():
        latest = records[-1]
        out[job] = {
            "ts": latest["ts"],
            "ok": latest["ok"],
            "status": latest["status"],
            "streak": fail_streak(records),
        }
    return out


def rotate_heartbeats() -> Path | None:
    """Cap the shared ledger while retaining enough history for health checks."""
    if not HEARTBEATS.exists():
        return None
    maximum = int(CONFIG.get("heartbeat_log_max_bytes", 1_000_000))
    if HEARTBEATS.stat().st_size <= maximum:
        return None

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    HEARTBEAT_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    archive = HEARTBEAT_ARCHIVE_DIR / f"{HEARTBEATS.stem}-{stamp}.jsonl"
    suffix = 1
    while archive.exists():
        archive = HEARTBEAT_ARCHIVE_DIR / f"{HEARTBEATS.stem}-{stamp}-{suffix}.jsonl"
        suffix += 1

    # Carry the newest record for every job into the fresh ledger before old
    # archives are pruned. Otherwise a job that stays dead long enough could
    # disappear from monitoring when its only historical archive expires.
    latest = latest_heartbeat_records()
    mode = HEARTBEATS.stat().st_mode & 0o777
    HEARTBEATS.replace(archive)
    HEARTBEATS.touch(mode=mode)
    with HEARTBEATS.open("a") as fh:
        for job in sorted(latest):
            fh.write(latest[job]["line"].rstrip("\n") + "\n")
    HEARTBEATS.chmod(mode)

    keep = int(CONFIG.get("heartbeat_log_archives", 5))
    archives = sorted(HEARTBEAT_ARCHIVE_DIR.glob(f"{HEARTBEATS.stem}-*.jsonl"), reverse=True)
    for expired in archives[keep:]:
        expired.unlink()
    return archive


def manifest_entry_for(job: str) -> dict | None:
    return mf.mac_ledger_index(MANIFEST).get(job)


def check_silent_jobs(beats: dict[str, dict], issues: list) -> None:
    """A job that used to report and has now gone quiet, or keeps failing.

    Limits come from config/expected.json. A job the manifest does not know
    still gets the default limit, so a new job is watched from its first beat.
    paused and retired entries never alert (a deliberate stop is not news).
    """
    for job, beat in sorted(beats.items()):
        entry = manifest_entry_for(job)
        if entry is not None and entry.get("state") != "active":
            continue
        name = entry["id"] if entry else job
        limit = (mf.silence_limit_hours(entry) if entry else None) or CONFIG["default_max_age_hours"]
        hrs = age_hours(beat["ts"])
        status = beat.get("status") or ("ok" if beat["ok"] else "fail")
        if hrs > limit:
            issues.append(
                (
                    "silent",
                    f"{name} has not reported in {humanize(hrs)} "
                    f"(expected at least every {humanize(limit)})",
                )
            )
            continue
        timeout = entry.get("start_timeout_minutes") if entry else None
        if status == "start":
            if timeout and hrs * 60 > timeout:
                issues.append(
                    ("failing", f"{name} started {humanize(hrs)} ago and never reported finishing")
                )
            continue
        # A per-job threshold replaces the old ignore list: the weekly Docs
        # Scout and the monthly audit alert only after two failed runs in a
        # row, and a "warn" (degraded optional leg) never alerts here.
        threshold = int(entry.get("fail_threshold", 1)) if entry else 1
        streak = beat.get("streak", 0 if status != "fail" else 1)
        if status == "fail" and streak >= threshold:
            runs = "its last run" if streak == 1 else f"its last {streak} runs"
            issues.append(("failing", f"{name} reported a failure on {runs}"))


def check_missing_agents(beats: dict[str, dict], issues: list) -> None:
    """A job that reports into the ledger but whose schedule is not loaded."""
    for job in sorted(beats):
        entry = manifest_entry_for(job)
        if entry is None or entry.get("state") != "active":
            continue
        label = entry.get("label")
        if not label:
            continue
        if not launchctl_info(label):
            issues.append(
                ("missing", f"{entry['id']} has no loaded schedule: its LaunchAgent ({label}) is gone")
            )


# ------------------------------------------------- fleet evidence (merged in)


def log_mtime(path: str) -> datetime | None:
    try:
        return datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.utc)
    except OSError:
        return None


def process_running(label: str) -> bool:
    """A KeepAlive service is healthy when launchd reports a live PID for it."""
    pid = launchctl_info(label).get("pid", "")
    return pid.isdigit() and int(pid) > 0


def evaluate_entry(entry: dict, history: dict[str, list[dict]]) -> dict:
    """fleet-health's per-label status, ported: ok | stale | failing |
    attention | unloaded | missing-evidence, plus the evidence time."""
    result = {
        "label": entry.get("label"),
        "state": "ok",
        "last_evidence_time": None,
        "minutes_since": None,
    }
    if entry.get("state") in ("paused", "retired", "planned"):
        result["state"] = "unloaded"
        return result
    evidence = entry.get("evidence")
    limit_h = mf.silence_limit_hours(entry)
    if evidence in ("manual", "none", "external"):
        return result
    if evidence == "process":
        result["state"] = "ok" if process_running(entry["label"]) else "stale"
        return result
    if evidence == "log_mtime":
        last = log_mtime(entry["path"])
        if last is None:
            result["state"] = "missing-evidence"
            return result
        minutes = (NOW - last).total_seconds() / 60.0
        result.update(last_evidence_time=last.isoformat(), minutes_since=round(minutes, 1))
        if limit_h is not None and minutes > limit_h * 60:
            result["state"] = "stale"
        return result
    if evidence == "heartbeat":
        records = history.get(mf.ledger_job(entry))
        if not records:
            result["state"] = "missing-evidence"
            return result
        latest = records[-1]
        minutes = (NOW - latest["ts"]).total_seconds() / 60.0
        result.update(last_evidence_time=latest["ts"].isoformat(), minutes_since=round(minutes, 1))
        timeout = entry.get("start_timeout_minutes")
        if latest["status"] == "fail" or (
            latest["status"] == "start" and timeout and minutes > timeout
        ):
            result["state"] = "failing"
        elif limit_h is not None and minutes > limit_h * 60:
            result["state"] = "stale"
        elif latest["status"] == "warn":
            result["state"] = "attention"
        return result
    # An evidence kind this Mac cannot read is never silently healthy.
    result["state"] = "missing-evidence"
    return result


def evaluate_fleet(history: dict[str, list[dict]]) -> list[dict]:
    return [evaluate_entry(e, history) for e in mf.fleet_entries(MANIFEST)]


def write_fleet_status(results: list[dict], path: Path | None = None) -> None:
    """The exact shape fleet-health wrote, so daily-brief-collect.sh and the
    Morning Brief keep working unchanged."""
    path = path or FLEET_STATUS_OUT
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"generated_at": NOW.isoformat(), "jobs": results}, indent=2) + "\n")
    tmp.replace(path)


def check_fleet_evidence(issues: list, history: dict[str, list[dict]]) -> None:
    """Jobs fleet-health watched that never write heartbeats: a log that
    stopped changing, or an always-on service with no running process."""
    for entry in mf.mac_entries(MANIFEST):
        if entry.get("state") != "active" or entry.get("severity") == "digest":
            continue
        evidence = entry.get("evidence")
        if evidence not in ("log_mtime", "process"):
            continue
        result = evaluate_entry(entry, history)
        if result["state"] == "ok":
            continue
        if evidence == "process":
            issues.append(("stopped", f"{entry['id']} ({entry['label']}) is not running"))
        elif result["state"] == "missing-evidence":
            issues.append(("silent", f"{entry['id']}: its log file is missing"))
        else:
            limit = mf.silence_limit_hours(entry) or CONFIG["default_max_age_hours"]
            issues.append((
                "silent",
                f"{entry['id']} has not written its log in {humanize(result['minutes_since'] / 60)} "
                f"(expected at least every {humanize(limit)})",
            ))


def is_always_on(plist: Path) -> bool:
    """True for KeepAlive daemons — the only jobs where restarts mean trouble.

    An interval job like song-ingest legitimately runs every five minutes, so
    its run count climbs by ~288 a day. Only a daemon that is meant to stay up
    forever should ever show a rising count.
    """
    try:
        with open(plist, "rb") as fh:
            data = plistlib.load(fh)
    except (OSError, ValueError):
        return False
    if data.get("StartInterval") or data.get("StartCalendarInterval"):
        return False
    return bool(data.get("KeepAlive")) or bool(data.get("RunAtLoad"))


def check_launchd(state: dict, issues: list, new_state: dict) -> None:
    """Crash loops in always-on daemons, and failed runs of scheduled jobs."""
    prev_runs = state.get("runs", {})
    runs_now: dict[str, int] = {}

    for plist in sorted(LAUNCH_AGENTS.glob("*.plist")):
        label = plist.stem
        if any(label.startswith(p) for p in CONFIG["ignore_label_prefixes"]):
            continue
        info = launchctl_info(label)
        if not info:
            continue
        runs = int(info.get("runs", 0))
        runs_now[label] = runs

        if is_always_on(plist):
            # Compare against the previous check. A daemon that is up should
            # not restart at all; the first check just records a baseline.
            before = prev_runs.get(label)
            if before is not None and runs - before >= CONFIG["crash_loop_restarts"]:
                # ...but restarts that already ended are history, not an alarm.
                # A service someone fixed this morning has a high delta and is
                # perfectly healthy now. Only shout if it is still unstable:
                # either not running, or running but too young to trust yet.
                up = uptime_minutes(info.get("pid", "")) if info.get("pid") else -1.0
                settled = CONFIG.get("crash_loop_settled_minutes", 30)
                if up < 0 or up < settled:
                    issues.append(
                        (
                            "crashloop",
                            f"{label} restarted {runs - before:,} times since the last check "
                            f"— it is failing and being restarted in a loop",
                        )
                    )
        else:
            # A scheduled job is not running between fires, so a non-zero exit
            # code is the result of its last real run.
            exit_code = info.get("last_exit", "")
            if exit_code.isdigit() and int(exit_code) != 0:
                issues.append(("exit", f"{label} last run failed with code {exit_code}"))

    new_state["runs"] = runs_now


def check_services(issues: list) -> None:
    """Local apps that should be answering on their port."""
    for svc in CONFIG["services"]:
        urls = svc.get("urls") or [svc["url"]]
        healthy = False
        for url in urls:
            try:
                with urllib.request.urlopen(url, timeout=svc.get("timeout", 6)) as response:
                    if response.status >= 500:
                        continue
                    prefix = svc.get("expected_server_prefix")
                    if prefix and not response.headers.get("Server", "").startswith(prefix):
                        continue
                    expected_json = svc.get("expected_json")
                    if expected_json:
                        body = json.loads(response.read(4096))
                        if not isinstance(body, dict) or any(
                            body.get(key) != value for key, value in expected_json.items()
                        ):
                            continue
                    healthy = True
                    break
            except (json.JSONDecodeError, urllib.error.URLError, OSError, ValueError,
                    http.client.HTTPException):
                # HTTPException (e.g. BadStatusLine from a non-HTTP listener)
                # is not an OSError; without it one odd port stopped the run.
                continue
        if not healthy:
            issues.append(("service", f"{svc['name']} is not answering at {', '.join(urls)}"))


def check_cli_signins(issues: list) -> None:
    """The logged-in CLIs that background writing jobs shell out to.

    Probed with an empty environment, the same way those jobs spawn them, so a
    stored sign-in that has quietly expired is caught before three weeks of
    briefs ship half-written.

    Only an auth-shaped failure is reported. A dead network fails this probe
    too, and on 23 August that is exactly what happened: every Docs Scout brief
    fell back to a raw list because DNS was down, and it was read as an expired
    sign-in for the next three weeks. Staying quiet on any other error is the
    point of this check, not a gap in it.
    """
    for check in CONFIG.get("cli_signin_checks", []):
        binary = shutil.which(check["bin"], path=CLI_PROBE_PATH)
        if not binary:
            continue
        env = {
            "HOME": str(HOME),
            "PATH": CLI_PROBE_PATH,
            "LANG": "en_US.UTF-8",
            "TERM": "dumb",
        }
        for key in ("USER", "LOGNAME", "TMPDIR"):
            value = os.environ.get(key)
            if value:
                env[key] = value
        try:
            result = subprocess.run(
                [binary, *check["args"]],
                input=check.get("stdin", ""),
                capture_output=True,
                text=True,
                timeout=check.get("timeout", 120),
                env=env,
            )
        except (subprocess.TimeoutExpired, OSError):
            continue
        if result.returncode == 0:
            continue
        output = f"{result.stdout}\n{result.stderr}".lower()
        # Report the evidence, not a guess. Until 2026-08-31 this said "is signed
        # out" whenever any marker matched and then threw the CLI's output away, so
        # a 3 AM failure could not be explained after the fact: the CLI was in fact
        # signed in and working. Keep the matched marker and a short excerpt.
        matched = next(
            (m for m in check.get("auth_error_markers", []) if m in output), None
        )
        if matched:
            excerpt = " ".join(output.split())[:160]
            issues.append((
                "signin",
                f"{check['name']} exited {result.returncode} and said: "
                f"\"{excerpt}\". Matched on \"{matched}\". "
                f"If it is really signed out, run `claude` then `/login`.",
            ))


def check_mirrored_files(issues: list) -> None:
    """Files kept in two places on purpose, which must stay identical.

    The Plaud transcript exporter has to live in personal-plaud to run at all,
    but it is day-job code, so it is gitignored there and backed up in the work
    repository instead. Two copies and nothing comparing them is exactly how a
    backup quietly stops matching the thing it is backing up.

    A missing copy is reported. A missing source is not: that means the pairing
    itself is out of date, which is a config problem, not a drift alarm.
    """
    for pair in CONFIG.get("mirrored_files", []):
        source = Path(pair["source"]).expanduser()
        copy = Path(pair["copy"]).expanduser()
        if not source.exists():
            continue
        if not copy.exists():
            issues.append(("drifted", f"{pair['name']}: the backup copy is missing ({copy})"))
            continue
        try:
            same = source.read_bytes() == copy.read_bytes()
        except OSError:
            continue
        if not same:
            refresh = pair.get("refresh", "")
            tail = f" — {refresh}" if refresh else ""
            issues.append(("drifted", f"{pair['name']}: the two copies no longer match{tail}"))


def check_big_logs(issues: list) -> None:
    """Runaway log files — the 2.2 MB error log that nothing noticed."""
    limit = CONFIG["log_size_mb"] * 1024 * 1024
    seen: set[Path] = set()
    for pattern in CONFIG["log_globs"]:
        # patterns are relative to the home folder and may contain wildcards
        # at any level, so glob from HOME rather than from a fixed parent.
        for path in HOME.glob(pattern):
            if path in seen or not path.is_file():
                continue
            seen.add(path)
            try:
                size = path.stat().st_size
            except OSError:
                continue
            if size > limit:
                issues.append(
                    (
                        "log",
                        f"{path.parent.parent.name}/{path.name} has grown to "
                        f"{size / 1024 / 1024:.1f} MB — something is writing errors in a loop",
                    )
                )


def check_at_risk_work(issues: list) -> None:
    """Work that exists only on this Mac: uncommitted or unpushed.

    Reported as one summary line each. Forty projects would otherwise produce
    forty notification lines and the message would stop being read.
    """
    projects = HOME / "Projects"
    dirty_repos: list[str] = []
    unpushed_repos: list[str] = []

    for repo in sorted(p for p in projects.iterdir() if (p / ".git").is_dir()):
        if repo.name in CONFIG["ignore_repos"]:
            continue
        # --no-optional-locks: a status check must never take index.lock
        # next to an agent worktree that is writing the same repository.
        if run(["git", "--no-optional-locks", "status", "--porcelain"], cwd=repo).strip():
            dirty_repos.append(repo.name)
        ahead = run(["git", "rev-list", "--count", "@{u}..HEAD"], cwd=repo).strip()
        if ahead.isdigit() and int(ahead) > 0:
            unpushed_repos.append(f"{repo.name} ({ahead})")

    def summarise(names: list[str], kind: str, phrase: str) -> None:
        if not names:
            return
        shown = ", ".join(names[:4])
        more = f" and {len(names) - 4} more" if len(names) > 4 else ""
        issues.append((kind, f"{len(names)} project(s) {phrase}: {shown}{more}"))

    summarise(dirty_repos, "uncommitted", "have unsaved changes")
    summarise(unpushed_repos, "unpushed", "have work not backed up to GitHub")


def check_behind_github(issues: list) -> None:
    """Merged work on GitHub that never reached this Mac.

    Cloud sessions merge into main, and scheduled jobs run the copy on this
    Mac. On 15 December 2026 about thirty projects were behind, some by a
    week, including a merged security fix. Only commits more than a day old
    count, so a merge from this morning stays quiet. A failed fetch (no
    network) compares against the last known state and never alarms by itself.
    """
    cutoff = NOW.timestamp() - CONFIG.get("behind_github_hours", 24) * 3600
    behind: list[str] = []
    repos = [p for p in (HOME / "Projects").iterdir() if not p.is_symlink()]
    repos += [HOME / extra for extra in CONFIG.get("extra_repos", [])]
    for repo in sorted(repos):
        if not (repo / ".git").is_dir() or repo.name in CONFIG["ignore_repos"]:
            continue
        run(["git", "fetch", "--quiet"], cwd=repo)
        times = run(["git", "log", "--format=%ct", "HEAD..@{u}"], cwd=repo).split()
        if any(t.isdigit() and int(t) < cutoff for t in times):
            behind.append(f"{repo.name} ({len(times)})")
    if behind:
        more = f" and {len(behind) - 4} more" if len(behind) > 4 else ""
        issues.append((
            "behind",
            f"{len(behind)} project(s) on this Mac are missing updates already merged on GitHub: "
            f"{', '.join(behind[:4])}{more}. Run scripts/update-projects.sh in Watchman.",
        ))


def check_production_branches(issues: list) -> None:
    """Only for apps documented as deployed from main (see CREATION-GUIDE)."""
    for name in CONFIG["production_from_main"]:
        repo = HOME / "Projects" / name
        if not (repo / ".git").exists():
            continue
        head = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo).strip()
        if head in ("main", "HEAD", ""):
            continue
        behind = run(["git", "rev-list", "--count", f"main..{head}"], cwd=repo).strip()
        if behind.isdigit() and int(behind) > 0:
            issues.append(
                (
                    "branch",
                    f"{name}: the live code is on branch '{head}', {behind} commits "
                    f"ahead of main — rebuilding from main would ship an older app",
                )
            )


def get_free_gb(path: Path = DISK_VOLUME) -> float:
    """Free space on the given volume, in GB (1024-based, matching Finder)."""
    usage = shutil.disk_usage(path)
    return usage.free / (1024 ** 3)


def disk_level(free_gb: float) -> str:
    """'none', 'warning', or 'urgent' from the configured thresholds (D3)."""
    urgent_gb = CONFIG.get("disk_urgent_gb", 10)
    warn_gb = CONFIG.get("disk_warn_gb", 20)
    if free_gb < urgent_gb:
        return "urgent"
    if free_gb < warn_gb:
        return "warning"
    return "none"


def disk_alert_text(free_gb: float) -> str:
    return (
        f"Mac storage low: {free_gb:.1f} GB free. Pause new agent sessions "
        f"and see the monthly list in Keeping Your Mac Organized."
    )


def check_disk_space(issues: list) -> None:
    """The eighth check: rides the existing twice-daily notification path."""
    free_gb = get_free_gb()
    if disk_level(free_gb) != "none":
        issues.append(("disk", disk_alert_text(free_gb)))


# -------------------------------------------------------------- disk-only mode


DISK_LEVEL_RANK = {"none": 0, "warning": 1, "urgent": 2}


def load_disk_state() -> dict:
    try:
        return json.loads(DISK_STATE_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def save_disk_state(state: dict) -> None:
    DISK_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    DISK_STATE_FILE.write_text(json.dumps(state, indent=2))


def effective_disk_level(free_gb: float, prev_level: str) -> str:
    """Hysteresis at both boundaries so the alarm does not flap.

    Downgrading a level requires free space to clear well past the line
    that would re-trigger it:
      - urgent only drops to warning once free space reaches
        urgent_gb + 2 (so hovering right at the urgent line does not
        toggle urgent and warning back and forth).
      - warning, or urgent recovering past its own line, only drops to
        none once free space reaches warn_gb + 2 (so hovering right at
        the warning line does not toggle warning and none).
    The warning-line hold never sustains urgent: recovering out of urgent
    through that band lands at warning, not urgent, because the hold only
    ever suppresses a fresh warning, never keeps a worse status alive past
    its own recovery line.
    """
    raw = disk_level(free_gb)
    urgent_gb = CONFIG.get("disk_urgent_gb", 10)
    warn_gb = CONFIG.get("disk_warn_gb", 20)
    reset_urgent_gb = urgent_gb + 2
    reset_warn_gb = warn_gb + 2

    if prev_level == "urgent" and raw != "urgent" and free_gb < reset_urgent_gb:
        return "urgent"
    if raw == "none" and prev_level != "none" and free_gb < reset_warn_gb:
        return "warning"
    return raw


def run_disk_only(dry_run: bool) -> int:
    """The --disk-only mode: just the disk check, on its own state and schedule."""
    free_gb = get_free_gb()
    stamp = datetime.now().strftime("%A %d %B, %-I:%M %p")

    # Read-only even for a real run at this point: a dry run must see the
    # same effective level a real run would use, without writing anything.
    state = load_disk_state()
    prev_level = state.get("level", "none")
    level = effective_disk_level(free_gb, prev_level)

    if dry_run:
        print(f"Watchman disk check, {stamp}\n")
        print(f"{free_gb:.1f} GB free, level: {level}")
        print("\n(dry run, nothing sent, state unchanged)")
        return 0

    last_urgent_raw = state.get("last_urgent_notified")
    last_urgent_notified = parse_ts(last_urgent_raw) if last_urgent_raw else None

    # Urgent pushes are gated only by their own hourly cooldown, never by a
    # "worse than before" comparison: without this, flapping across the
    # urgent line (9.9, then 10.1, then 9.9 GB) would count each return to
    # urgent as "worse than warning" and resend every time, bypassing the
    # hourly limit entirely.
    if level == "urgent":
        should_notify = last_urgent_notified is None or age_hours(last_urgent_notified) >= 1
    elif level == "warning":
        should_notify = DISK_LEVEL_RANK[level] > DISK_LEVEL_RANK[prev_level]
    else:
        should_notify = False

    delivery = ""
    if should_notify:
        sent = notify(
            "Mac storage low" if level == "warning" else "Mac storage critically low",
            disk_alert_text(free_gb),
            "high" if level == "urgent" else "default",
        )
        state["last_notified"] = NOW.isoformat()
        if level == "urgent":
            state["last_urgent_notified"] = NOW.isoformat()
        delivery = ", push accepted" if sent else ", PUSH REJECTED (Mac banner only)"

    state["level"] = level
    save_disk_state(state)
    write_heartbeat(True, f"{level} ({free_gb:.1f} GB free)", job="watchman-disk")

    print(f"Watchman disk check, {stamp}\n")
    print(f"{free_gb:.1f} GB free, level: {level}{delivery}")
    return 0


# ------------------------------------------------------------------ output


HEADINGS = {
    "disk": "Storage low",
    "crashloop": "Failing in a loop",
    "silent": "Gone quiet",
    "missing": "Schedule missing",
    "stopped": "Not running",
    "failing": "Reported a failure",
    "exit": "Exited with an error",
    "signin": "Signed out",
    "service": "Not answering",
    "drifted": "Two copies no longer match",
    "log": "Runaway log file",
    "branch": "Live code not on main",
    "uncommitted": "Not saved",
    "unpushed": "Not backed up",
    "behind": "Out of date on this Mac",
    "watchman": "Watchman itself",
}
ORDER = list(HEADINGS)


def run_guarded(checks: list, issues: list) -> None:
    """Run each (name, callable) check; a crash becomes an issue, not silence.

    Silence means healthy, so a check that throws and stops the run would
    look exactly like "all fine". Each failure is reported and the rest run.
    """
    for name, check in checks:
        try:
            check()
        except Exception as exc:  # reported below, never swallowed
            issues.append(("watchman", f"the {name} check crashed ({type(exc).__name__}: {exc})"))


def issue_key(kind: str, message: str) -> str:
    """The same problem on a later run, whatever its counts say today.

    "failed on its last 6 runs" and "failed on its last 7 runs" are one
    problem, so digits are ignored. A list that gains or loses a name is a
    change and reads as new.
    """
    return f"{kind}|{re.sub(r'[0-9][0-9.,:]*', '#', message)}"


def plan_push(issues: list, state: dict) -> dict:
    """Decide what, if anything, is worth interrupting Anthony for.

    Until 15 December 2026 every run pushed the whole list at high priority.
    The same 11 to 15 lines arrived twice a day, and real failures then sat
    unread for 6 to 16 days. Now a push goes out only when something is new,
    or once a day as a quiet reminder of what is still waiting.
    """
    known = state.get("issues", {})
    seen = {}
    fresh = []
    for kind, message in issues:
        key = issue_key(kind, message)
        seen[key] = known.get(key, NOW.isoformat())
        if key not in known:
            fresh.append((kind, message))
    cleared = len([k for k in known if k not in seen])
    last = parse_ts(state.get("last_push", ""))
    quiet_hours = CONFIG.get("repeat_reminder_hours", 24)
    reminder_due = bool(issues) and (last is None or (NOW - last).total_seconds() >= quiet_hours * 3600)
    return {
        "seen": seen,
        "fresh": fresh,
        "cleared": cleared,
        "send": bool(fresh) or reminder_due,
    }


def push_text(issues: list, plan: dict) -> tuple[str, str]:
    fresh = plan["fresh"]
    waiting = len(issues) - len(fresh)
    if fresh:
        title = f"{len(fresh)} new thing{'s' if len(fresh) != 1 else ''} need{'s' if len(fresh) == 1 else ''} you"
        body = build_report(fresh)
        if waiting:
            oldest = min(plan["seen"].values())[:10]
            body += f"\n\n{waiting} older item{'s' if waiting != 1 else ''} still waiting, the oldest since {oldest}."
    else:
        title = f"Still waiting: {len(issues)} thing{'s' if len(issues) != 1 else ''} (nothing new)"
        body = build_report(issues)
    if plan["cleared"]:
        body += f"\n\nCleared since last time: {plan['cleared']}."
    return title, body


def build_report(issues: list) -> str:
    if not issues:
        return "All clear — nothing needs you."
    lines = []
    for kind in ORDER:
        items = [msg for k, msg in issues if k == kind]
        if not items:
            continue
        lines.append(f"{HEADINGS[kind]}:")
        lines += [f"  • {m}" for m in items]
        lines.append("")
    return "\n".join(lines).strip()


def desktop(title: str, body: str) -> None:
    """A banner on the Mac. Best effort — never let this stop the run."""
    run([
        "osascript", "-e",
        f'display notification {json.dumps(body[:200])} with title {json.dumps(title)}',
    ])


def load_notify_config() -> dict:
    """This project's own phone-notification config.

    Migrated off The Room's config.json on 2026-08-16 (Section 4 D2, Room
    mothball). Deliberately no fallback to any other project's config: a
    missing or unreadable file means no push tonight, not a silent read of
    someone else's file. That keeps the failure loud (the Mac banner still
    fires every time — see notify() below) instead of quietly resurrecting
    a dependency this migration exists to remove.

    Type-validates every level: a syntactically valid but wrong-shaped file
    (a JSON array, or an `ntfy` value that isn't an object) must degrade to
    "no config" — same as missing/malformed — never raise inside notify().
    """
    try:
        data = json.loads(NOTIFY_CONFIG.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        print(f"watchman: {NOTIFY_CONFIG} is not a JSON object; ignoring", file=sys.stderr)
        return {}
    ntfy = data.get("ntfy", {})
    if not isinstance(ntfy, dict):
        print(f"watchman: {NOTIFY_CONFIG} 'ntfy' key is not a JSON object; ignoring", file=sys.stderr)
        return {}
    return ntfy


def notify(title: str, body: str, priority: str = "default") -> bool:
    """Tell Anthony. Phone via ntfy, and the Mac as well — always.

    A 2xx from ntfy means the *server* accepted the message. It says nothing
    about whether the phone is subscribed, and on July 27 2026 it was not:
    the Watchman had been reporting successful delivery to a phone that never
    received anything. So the Mac notification is no longer a fallback that
    only fires when the push errors — it always fires, because it is the one
    leg that can be verified from here.
    """
    ntfy = load_notify_config()

    desktop(title, body)

    if ntfy.get("enabled") and ntfy.get("topic"):
        url = f"{ntfy.get('server', 'https://ntfy.sh').rstrip('/')}/{ntfy['topic']}"
        # curl, not urllib: this Mac's python.org build has no CA bundle wired
        # up, so every https urlopen fails with CERTIFICATE_VERIFY_FAILED.
        # curl uses the system trust store and always works here.
        code = run([
            "curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
            "--max-time", "15",
            "-H", f"Title: {title}",
            "-H", f"Priority: {priority}",
            "-H", "Tags: eyes",
            "-d", body,
            url,
        ]).strip()
        if code.startswith("2"):
            return True

    return False


def write_heartbeat(ok: bool, detail: str, job: str = "watchman") -> None:
    try:
        with open(HEARTBEATS, "a") as fh:
            fh.write(json.dumps({
                "job": job,
                "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "ok": ok,
                "detail": detail,
            }) + "\n")
    except OSError:
        pass


# ----------------------------------------------------------------- beacon


def utc_rfc3339(dt: datetime) -> str:
    """A ledger time as RFC 3339 UTC. Naive ledger times were already read as
    this Mac's local zone by parse_ts, which is only correct on this Mac:
    that is why the conversion happens here and not in the cloud."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def clean_detail(text: str) -> str:
    """Plain text, one line, at most 140 characters."""
    return " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())[:140]


def load_ops_config() -> dict:
    """config/ops.json, or {} when missing, malformed or wrong-shaped."""
    try:
        data = json.loads(OPS_CONFIG.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    if data.get("enabled") is False:
        return {}
    if not isinstance(data.get("beat_url"), str) or not isinstance(data.get("token"), str):
        return {}
    if not data["beat_url"].startswith("https://") or not data["token"]:
        return {}
    if data["token"].startswith("PASTE-"):
        return {}  # the template copied but not filled in
    return data


def load_beacon_state() -> dict:
    try:
        data = json.loads(BEACON_STATE_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def build_beacon_batch(
    history: dict[str, list[dict]],
    sent: dict,
    log_times: dict[str, datetime | None],
    services_down: list[str],
    now: datetime = None,
) -> tuple[list[dict], dict]:
    """The beats to send now and the per-entry marks to save once they land.

    Only entries whose newest evidence changed since the last accepted post
    are sent, plus mac-services and mac-alive every time. Only active Mac
    entries are relayed, under their manifest job name (neutral ids such as
    work-ingest, never the ledger name), and detail only where the manifest
    says allow. Nothing else from the ledger leaves the Mac.
    """
    now = now or datetime.now(timezone.utc)
    beats: list[dict] = []
    marks: dict = {}
    by_id = {e["id"]: e for e in mf.mac_entries(MANIFEST)}
    for entry in mf.mac_entries(MANIFEST):
        if entry.get("state") != "active" or entry["id"] in ("mac-alive", "mac-services"):
            continue
        evidence = entry.get("evidence")
        detail = ""
        if evidence == "heartbeat":
            records = history.get(mf.ledger_job(entry))
            if not records:
                continue
            latest = records[-1]
            ts, status, detail = latest["ts"], latest["status"], latest.get("detail", "")
        elif evidence == "log_mtime":
            ts = log_times.get(entry["id"])
            if ts is None:
                continue
            status = "ok"
        else:
            continue
        stamp = utc_rfc3339(ts)
        if (ts - now).total_seconds() > 600:
            continue  # a clock-skewed line; the cloud would reject it anyway
        mark = [stamp, status]
        if sent.get(entry["id"]) == mark:
            continue
        beat = {"v": 1, "job": mf.beat_job(entry), "host": "mac", "status": status,
                "ts": stamp, "source": "ledger"}
        if entry.get("detail") == "allow" and detail:
            beat["detail"] = clean_detail(detail)
        beats.append(beat)
        marks[entry["id"]] = mark

    stamp = utc_rfc3339(now)
    services = {"v": 1, "job": "mac-services", "host": "mac",
                "status": "fail" if services_down else "ok", "ts": stamp, "source": "beacon"}
    if services_down and by_id.get("mac-services", {}).get("detail") == "allow":
        services["detail"] = clean_detail("not running: " + ", ".join(sorted(services_down)))
    beats.append(services)
    beats.append({"v": 1, "job": "mac-alive", "host": "mac", "status": "ok", "ts": stamp,
                  "source": "beacon"})
    return beats, marks


def curl_with_config(lines: list[str], data_file: Path | None = None, timeout: int = 25) -> str:
    """Run curl with its options on stdin, so the token and ping URL never
    appear in the process list. Returns the HTTP status code, or ''.

    curl, not urllib: this Mac's python.org build has no CA bundle wired up.
    """
    config = "\n".join(lines) + "\n"
    cmd = ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", str(timeout),
           "--config", "-"]
    if data_file is not None:
        cmd += ["--data-binary", f"@{data_file}"]
    try:
        p = subprocess.run(cmd, input=config, capture_output=True, text=True, timeout=timeout + 5)
        return p.stdout.strip()
    except (subprocess.SubprocessError, OSError):
        return ""


def _curl_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def post_beats(ops: dict, beats: list[dict]) -> str:
    payload = BEACON_STATE_FILE.parent / "beacon-payload.json"
    payload.parent.mkdir(parents=True, exist_ok=True)
    payload.write_text(json.dumps({"beats": beats}))
    try:
        return curl_with_config(
            [
                f"url = {_curl_quote(ops['beat_url'])}",
                'request = "POST"',
                'header = "Content-Type: application/json"',
                f"header = {_curl_quote('X-Ops-Token: ' + ops['token'])}",
            ],
            data_file=payload,
        )
    finally:
        try:
            payload.unlink()
        except OSError:
            pass


def ping_healthchecks(ops: dict) -> str:
    url = ops.get("hc_ping_url")
    if not isinstance(url, str) or not url.startswith("https://"):
        return ""
    return curl_with_config([f"url = {_curl_quote(url)}", "retry = 2"], timeout=10)


def run_beacon(dry_run: bool) -> int:
    """--beacon: relay changed Mac jobs plus mac-alive to the cloud monitor.

    A no-op (one log line) until config/ops.json exists. Never raises: the
    disk check that shares this run must keep working whatever happens here.
    """
    try:
        ops = load_ops_config()
        if not ops and not dry_run:
            print("beacon: config/ops.json missing or incomplete; nothing sent")
            return 0
        history = heartbeat_history(limit=1)
        log_times = {
            e["id"]: log_mtime(e["path"])
            for e in mf.mac_entries(MANIFEST, "log_mtime") if e.get("state") == "active"
        }
        services_down = [
            e["id"] for e in mf.mac_entries(MANIFEST, "process")
            if e.get("state") == "active" and not process_running(e["label"])
        ]
        sent = load_beacon_state()
        beats, marks = build_beacon_batch(history, sent.get("sent", {}), log_times, services_down)
        if dry_run:
            print(f"beacon (dry run): would send {len(beats)} beat(s)")
            for b in beats:
                print(f"  {b['job']} {b['status']} {b['ts']}")
            return 0
        code = post_beats(ops, beats)
        if code.startswith("2"):
            sent.setdefault("sent", {}).update(marks)
            sent["last_post"] = utc_rfc3339(datetime.now(timezone.utc))
            BEACON_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            BEACON_STATE_FILE.write_text(json.dumps(sent, indent=2, sort_keys=True))
            result = f"sent {len(beats)} beat(s), HTTP {code}"
        else:
            result = f"post failed (HTTP {code or 'none'}); {len(beats)} beat(s) kept for the next run"
        hc = ping_healthchecks(ops)
        print(f"beacon: {result}" + (f"; healthchecks HTTP {hc}" if hc else ""))
    except Exception as exc:  # noqa: BLE001 - the disk check must survive anything here
        print(f"beacon: error {type(exc).__name__}: {exc}")
    return 0


# -------------------------------------------------------------------- main


def main() -> int:
    ap = argparse.ArgumentParser(description="Check this Mac and report what needs Anthony.")
    ap.add_argument("--dry-run", action="store_true", help="check and print; never notify or save")
    ap.add_argument("--report", action="store_true", help="print the report even when all is well")
    ap.add_argument(
        "--test-notify", action="store_true",
        help="send one real test push through the configured notify channel, then exit",
    )
    ap.add_argument(
        "--disk-only", action="store_true",
        help="run only the disk-space check, on its own 10-minute schedule",
    )
    ap.add_argument(
        "--beacon", action="store_true",
        help="relay changed jobs and mac-alive to the cloud monitor (config/ops.json)",
    )
    args = ap.parse_args()

    if args.disk_only:
        code = run_disk_only(args.dry_run)
        if args.beacon:
            run_beacon(args.dry_run)
        return code

    if args.beacon:
        return run_beacon(args.dry_run)

    if args.test_notify:
        sent = notify(
            "Watchman test notification",
            "This is a real test push from Watchman's own notify config. "
            "If your phone did not buzz, the phone leg is broken.",
            "default",
        )
        if sent:
            print("push accepted")
            return 0
        print("PUSH REJECTED (only the Mac banner fired) — exit code 2")
        return 2

    try:
        state = json.loads(STATE_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        state = {}
    new_state: dict = {}

    issues: list[tuple[str, str]] = []
    if not args.dry_run:
        rotate_heartbeats()
    beats = read_heartbeats()
    history = heartbeat_history()

    checks = [
        ("storage", lambda: check_disk_space(issues)),
        ("launchd", lambda: check_launchd(state, issues, new_state)),
        ("gone quiet", lambda: check_silent_jobs(beats, issues)),
        ("schedule missing", lambda: check_missing_agents(beats, issues)),
        ("fleet evidence", lambda: check_fleet_evidence(issues, history)),
        ("services", lambda: check_services(issues)),
        ("sign-ins", lambda: check_cli_signins(issues)),
        ("mirrored files", lambda: check_mirrored_files(issues)),
        ("log size", lambda: check_big_logs(issues)),
        ("live branches", lambda: check_production_branches(issues)),
        ("unsaved work", lambda: check_at_risk_work(issues)),
        ("behind GitHub", lambda: check_behind_github(issues)),
    ]
    run_guarded(checks, issues)
    # If the launchd check crashed, keep the old crash-loop baseline so the
    # next run can still compare restart counts.
    if "runs" not in new_state and "runs" in state:
        new_state["runs"] = state["runs"]

    report = build_report(issues)
    stamp = datetime.now().strftime("%A %d %B, %-I:%M %p")

    if issues or args.report or args.dry_run:
        print(f"Watchman — {stamp}\n")
        print(report)

    if args.dry_run:
        print(f"\n(dry run — {len(issues)} issue(s) found, nothing sent)")
        return 0

    REPORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    REPORT_FILE.write_text(f"Watchman — {stamp}\n\n{report}\n")
    try:
        write_fleet_status(evaluate_fleet(history))
    except OSError as exc:
        print(f"watchman: could not write {FLEET_STATUS_OUT}: {exc}", file=sys.stderr)

    delivery = ""
    plan = plan_push(issues, state)
    new_state["issues"] = plan["seen"]
    new_state["last_push"] = state.get("last_push", "")
    if issues and plan["send"]:
        # Only a new problem can be urgent. A week-old one is a reminder.
        urgent = any(k in ("crashloop", "service", "missing", "watchman") for k, _ in plan["fresh"])
        title, body = push_text(issues, plan)
        sent = notify(title, body, "high" if urgent else ("default" if plan["fresh"] else "low"))
        new_state["last_push"] = NOW.isoformat()
        # "accepted" is the honest word: ntfy returning 2xx proves the server
        # took the message, not that a phone was subscribed to receive it.
        delivery = ", push accepted" if sent else ", PUSH REJECTED (Mac banner only)"
    elif issues:
        delivery = ", nothing new so no push"

    new_state["last_run"] = NOW.isoformat()
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(new_state, indent=2))
    write_heartbeat(True, f"{len(issues)} issue(s){delivery}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
