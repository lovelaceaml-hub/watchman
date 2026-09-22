#!/usr/bin/env python3
"""Watchman — the one thing that tells Anthony when something needs him.

Reads what already exists on this Mac (the heartbeat ledger, launchd, local
services, git state) and sends ONE phone notification when something is wrong.
Silence means everything is fine.

Uses no AI credits and installs nothing new: the phone channel is its own
ntfy topic, kept in config/notify.json (chmod 600, gitignored) so the topic
never lands in this repo's history.

    python3 watchman.py                # check, notify if needed
    python3 watchman.py --dry-run      # check and print, never notify or save state
    python3 watchman.py --report       # print the full report even when all is well
    python3 watchman.py --test-notify  # send one real test push, then exit
"""
from __future__ import annotations

import argparse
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
UID = 501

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


def latest_heartbeat_records() -> dict[str, dict]:
    """Latest full record per job across current and retained ledgers."""
    latest: dict[str, dict] = {}
    archives = sorted(HEARTBEAT_ARCHIVE_DIR.glob(f"{HEARTBEATS.stem}-*.jsonl"))
    for ledger in [*archives, HEARTBEATS]:
        if not ledger.exists():
            continue
        for line in ledger.read_text(errors="replace").splitlines():
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            job = d.get("job")
            if not job:
                continue
            # format A: {"job","ts","ok"}   format B: {"job","timestamp","status"}
            ts = parse_ts(d.get("ts") or d.get("timestamp") or "")
            if ts is None:
                continue
            ok = d["ok"] if "ok" in d else (d.get("status") == "ok")
            prev = latest.get(job)
            if prev is None or ts > prev["ts"]:
                latest[job] = {"ts": ts, "ok": bool(ok), "line": line}
    return latest


def read_heartbeats() -> dict[str, dict]:
    """Latest health per job, normalising both record formats in the ledgers."""
    return {
        job: {"ts": record["ts"], "ok": record["ok"]}
        for job, record in latest_heartbeat_records().items()
    }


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


def check_silent_jobs(beats: dict[str, dict], issues: list) -> None:
    """A job that used to report and has now gone quiet."""
    expected = CONFIG["expected_intervals_hours"]
    for job, beat in sorted(beats.items()):
        if job in CONFIG["ignore_jobs"]:
            continue
        limit = expected.get(job, CONFIG["default_max_age_hours"])
        hrs = age_hours(beat["ts"])
        if hrs > limit:
            issues.append(
                (
                    "silent",
                    f"{job} has not reported in {humanize(hrs)} "
                    f"(expected at least every {humanize(limit)})",
                )
            )
        # These two jobs deliberately use a non-zero heartbeat for a degraded
        # *optional leg* (the weekly Drive mirror and the audit's findings),
        # while their LaunchAgent exits successfully. Their launchd exit code
        # remains the authoritative failure signal; otherwise an old warning
        # would make every later healthy run look broken.
        elif (
            not beat["ok"]
            and job not in CONFIG.get("heartbeat_failure_ignored_jobs", [])
        ):
            issues.append(("failing", f"{job} reported a failure on its last run"))


def check_missing_agents(beats: dict[str, dict], issues: list) -> None:
    """A job that reports into the ledger but whose schedule is not loaded."""
    for job in sorted(beats):
        if job in CONFIG["ignore_jobs"]:
            continue
        label = CONFIG["job_to_label"].get(job)
        if not label:
            continue
        if not launchctl_info(label):
            issues.append(
                ("missing", f"{job} has no loaded schedule — its LaunchAgent ({label}) is gone")
            )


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
            except (json.JSONDecodeError, urllib.error.URLError, OSError, ValueError):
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
        if run(["git", "status", "--porcelain"], cwd=repo).strip():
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
    "failing": "Reported a failure",
    "exit": "Exited with an error",
    "signin": "Signed out",
    "service": "Not answering",
    "drifted": "Two copies no longer match",
    "log": "Runaway log file",
    "branch": "Live code not on main",
    "uncommitted": "Not saved",
    "unpushed": "Not backed up",
}
ORDER = list(HEADINGS)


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
    args = ap.parse_args()

    if args.disk_only:
        return run_disk_only(args.dry_run)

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

    check_disk_space(issues)
    check_launchd(state, issues, new_state)
    check_silent_jobs(beats, issues)
    check_missing_agents(beats, issues)
    check_services(issues)
    check_cli_signins(issues)
    check_mirrored_files(issues)
    check_big_logs(issues)
    check_production_branches(issues)
    check_at_risk_work(issues)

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

    delivery = ""
    if issues:
        urgent = any(k in ("crashloop", "service", "missing") for k, _ in issues)
        sent = notify(
            f"{len(issues)} thing{'s' if len(issues) != 1 else ''} need you",
            report,
            "high" if urgent else "default",
        )
        # "accepted" is the honest word: ntfy returning 2xx proves the server
        # took the message, not that a phone was subscribed to receive it.
        delivery = ", push accepted" if sent else ", PUSH REJECTED (Mac banner only)"

    new_state["last_run"] = NOW.isoformat()
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(new_state, indent=2))
    write_heartbeat(True, f"{len(issues)} issue(s){delivery}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
