# Watchman handoff

## Current state

Watchman runs at 3:00 AM and 8:00 AM through `com.anthony.watchman`. It checks heartbeat freshness, launchd health, localhost services, large logs, production branches, and Git backup risk.

Section 11 added bounded rotation for `/Users/anthony/Automation/heartbeats.jsonl`: rotate above 1,000,000 bytes, retain five archives outside Git at `/Users/anthony/.claude/backups/watchman-heartbeats`, and read retained archives plus the current ledger. It also checks every approved Video Transcriber fallback port and verifies the responding service identity. Browser Shield owns port 8765 today and Video Transcriber answers on 8766; neither can make the other look healthy by accident.

## Verify

```bash
/usr/bin/python3 /Users/anthony/Projects/watchman/test_watchman.py
/usr/bin/python3 /Users/anthony/Projects/watchman/watchman.py --dry-run
```

The first line is the full suite: since 2026-10-17 it needs Anthony's explicit approval for that run (AGENTS.md). Otherwise run only the affected test classes. In GitHub the suite runs only from a manual "Run workflow" with `full_suite_approved` set to true.

The dry run must not rotate files, save state, or send notifications. Sandbox-restricted runs can falsely report localhost services as unavailable; use a real local run for final service evidence.

## Privacy and rollback

Heartbeat payloads, notification destinations, and local service data stay outside Git. Revert the Section 11 commit to restore the prior code; retained heartbeat archives remain under `/Users/anthony/.claude/backups/watchman-heartbeats` and are not deleted by a code rollback.

## The Room mothball migration (2026-08-16)

Watchman migrated off The Room's ntfy config as part of the Room mothball (`/Users/anthony/Projects/docs/room-mothball/RECIPE.md`, Section 4 D2, Anthony's decision D2-a = retire). Commit `fc0784b`.

- Watchman now reads its own ntfy settings from `/Users/anthony/Projects/watchman/config/notify.json` (chmod 600, gitignored; committed template at `config/notify.example.json`). It no longer reads `~/Projects/the-room/config/config.json` at runtime.
- There is no fallback to The Room's config — if `notify.json` is missing or unreadable, notification sends fail rather than reading the old path.
- Verified with `--test-notify`: exit 0, `push accepted` on the real phone.
- `state.json` and the heartbeat ledger (`/Users/anthony/Automation/heartbeats.jsonl`) are unaffected by this change — same rotation and archive behavior as before.
- The Room's own 7am ntfy digest was retired with the mothball; watchman's morning report (then 7:45, now 3:00 and 8:00) is now the only phone channel for "needs you" items.
- Rollback: `git revert fc0784b` in this repo, then restart the watchman LaunchAgent (see RECIPE.md step D).

## Cloud monitor and fleet-health merge (2026-10-06, lane X1a)

- `config/expected.json` is the single manifest for this Mac and the cloud monitor (`docs/HEARTBEAT-SCHEMA.md`). `config.json` no longer holds `expected_intervals_hours`, `job_to_label`, `ignore_jobs` or `heartbeat_failure_ignored_jobs`.
- Behaviour changes: failures use per-job `fail_threshold` (weekly Docs Scout and monthly audit: 2 in a row); `status: attention` is a warning, never an alert; `{ok: null, status: "ok"}` (om-reporting-base-ingest) now reads as healthy; `browser-shield-watv-emergency-archive` (30 h), `mymemo-helper` (6 h) and `mymemo-online-mission` (30 h, start timeout 2 h) have explicit limits; `git --no-optional-locks status` in the at-risk check; messages use manifest ids (`work-ingest`, not the ledger name).
- New: `log_mtime` and `process` evidence (ported from fleet-health), reported under "Gone quiet" and "Not running" (digest-severity entries are listed in fleet-status only); `fleet-status` written on every full run to `fleet_status_out` in `config.json`.
- New: `--beacon` (relay to the cloud monitor, no-op without `config/ops.json`); `data/beacon-state.json` remembers what was sent.
- Cloud: `supabase/migrations/20261006070000_ops_schema.sql` (schema `ops`, RLS on, no policies, no API grants, retention cron), `supabase/functions/{beat,monitor,notify,status}`. Deno tests: `cd supabase/functions && deno test --allow-env tests/`.
- Tokens: `python3 scripts/make-ops-tokens.py` on a trusted machine (prints only hashes; plaintext goes to a chmod 600 file). Manifest to cloud: `python3 scripts/manifest-sync-sql.py`.
- Rollback: remove `--beacon` from the watchman-disk plist and revert the commit. Cloud rollback: `drop schema ops cascade; select cron.unschedule('ops-retention'); select cron.unschedule('ops-monitor');` and delete the four functions.

## Weekly Sabbath School job added (2026-10-14)

- `config/expected.json` gains `work-weekly-pull` (ledger job `wmc-sabbath-weekly`, label `com.anthony.wmc-sabbath-weekly`, 240 hours of silence allowed). It writes a heartbeat only on Mondays or a catch-up day, so a 30 hour limit would page falsely. The test label list now counts 40 jobs.
- 2026-10-14: the Mac's checkout was pulled up to date (it had been behind since the 2026-10-06 cloud monitor merge). Tests 133 OK; dry run matches the old report plus one new alert, `docs-scout-weekly` (10 failed runs), which the old ignore list had hidden. The disk job ran clean under launchd. The installed `com.anthony.watchman-disk` plist was left without `--beacon`, since `config/ops.json` does not exist and the cloud monitor is not set up on this Mac.
- If the cloud monitor's job table is loaded from this file, re-run its sync (`scripts/manifest-sync-sql.py`) so the cloud side knows the new id.
