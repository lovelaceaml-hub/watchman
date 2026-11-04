# Watchman — Creation Guide

Why it is built the way it is, for whoever changes it next.

## The problem it was built for

A review on 26 July 2026 found three failures that had gone unnoticed:

- **Personal Plaud** had crashed and been restarted **over 8,000 times** since 24 July,
  because a copy started by hand during setup on 23 July never shut down and kept the port.
  The app still appeared to work, because the leftover copy was answering. Its error log had
  reached 2.2 MB.
- **The Academy Quiz sync job** had been dead since 22 July while its setup guide still said
  it ran every morning.
- **The dashboard meant to show job health** was displaying a snapshot from 6 July and checked
  a hard-coded list of five jobs, one of which no longer existed.

Every ingredient needed to catch all three already existed. Nothing joined them.

## Design decisions

**Silence means healthy.** Watchman never sends an "all is well" message. A daily notification
that is usually empty gets swiped away without reading, and then the one that matters gets
swiped away too.

**No new infrastructure.** No new notification service, no new database, no new dependency.
It reads the heartbeat ledger that eleven scripts already write to, and originally sent
through The Room's existing phone channel. (Since 2026-08-16, when The Room was mothballed,
Watchman owns its own copy of that channel's config instead — see
`/Users/anthony/Projects/docs/room-mothball/RECIPE.md`.)

**It never stores the phone address in Git.** The ntfy topic lives in this project's own
gitignored `config/notify.json`, read at the moment of sending. Nothing private is ever
committed, so the repo is safe to back up.

**Crash detection only applies to always-on daemons.** This is the subtlety worth preserving.
`launchd` counts every start as a "run", so `song-ingest` — which fires every five minutes —
legitimately reaches ~288 runs a day. Flagging on run count alone reported it as a crash loop.
`is_always_on()` reads the job's own plist: if it has `StartInterval` or
`StartCalendarInterval` it is a scheduled job and its run count is meaningless; only a
`KeepAlive` daemon should ever show a rising count.

**Crash detection uses the delta, not the total.** Personal Plaud's count stays at 8,350
forever until reboot, even though it is now healthy. Comparing against the previous check
means a fixed service goes quiet immediately, and a new loop is caught within a day. The first
run records a baseline and says nothing.

**Branch warnings are opt-in per project.** An early version flagged every repo whose checked-
out branch was ahead of `main`. Codex pointed out this was wrong for two of the three: the
Preaching and Academy Quiz branches are deliberate launch candidates and protected previews,
with production intentionally on the older code. Only projects listed in `production_from_main`
are checked, and only Study Rooms is listed.

**Git noise is summarised.** Forty projects would produce forty lines. Uncommitted and
unpushed work each collapse to a single line naming the first four.

**It sends through `curl`, not Python.** The python.org build on this Mac has no CA bundle
wired up, so every `urllib` https request fails with `CERTIFICATE_VERIFY_FAILED`. This was
found during live testing, not assumed. `curl` uses the system trust store and works.

**It reports on itself.** Watchman writes its own heartbeat, so if Watchman ever stops running,
the next run notices its own gap — and `check_missing_agents` notices if its schedule is
removed. This was verified: before installing the schedule, it correctly reported that its own
LaunchAgent was missing.

**A heartbeat warning is not always a process failure.** `docs-scout-weekly` can finish its
briefs while its optional Google Drive archive mirror is unavailable, and the monthly
`ai-system-audit` can record `attention` for findings that are already resolved on the next
read. Since 2026-10-06 those two jobs have `fail_threshold: 2` in `config/expected.json`
(the old `heartbeat_failure_ignored_jobs` list is gone): Watchman still reports
their silence, a missing LaunchAgent, or a non-zero LaunchAgent exit code, but it does not
re-alert on the old optional-leg/status line. This keeps a healthy schedule green without
discarding the stronger runtime signals.

## Layout

```
watchman.py       the whole check — standard library only
config.json       what to expect; no secrets
test_watchman.py  the tests (133 as of 2026-11-03)
launchagent/      the 3:00 AM and 8:00 AM schedule
scripts/install.sh  refuses to schedule a check that does not run
data/             state, last report, log — all gitignored
```

`data/state.json` holds the previous run counts, which is what makes delta-based crash
detection possible. Deleting it is harmless: the next run just re-records a baseline.

## Testing

The tests feed synthetic failures — a job gone quiet, a failing job, an interval job that must
*not* be mistaken for a crash loop, twelve dirty repos that must collapse to one line. One test
replays the real Academy Quiz outage to confirm it would now be caught.

```bash
cd ~/Projects/watchman && /usr/bin/python3 test_watchman.py
```

Running the whole test file is a full-suite run. Since 2026-10-17 that needs Anthony's
explicit approval first (see AGENTS.md). Without it, run only the tests for what changed,
for example `/usr/bin/python3 -m unittest test_watchman.TestDiskSpaceCheck`.

## Deliberately not built

- **A web dashboard.** The predecessor failed precisely because it required remembering to
  open it. A push you cannot avoid is the whole point.
- **Auto-fixing.** Watchman reports; it does not restart, merge, or commit anything. A monitor
  that also acts is a monitor you cannot trust to tell you the truth.
- **One service to replace all schedulers and notification channels.** Codex's warning, kept
  deliberately: consolidating seven notification mechanisms into one creates a single point of
  failure for all of them. Watch centrally, add adapters gradually.
