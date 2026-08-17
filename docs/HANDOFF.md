# Watchman handoff

## Current state

Watchman runs at 3:00 AM and 8:00 AM through `com.anthony.watchman`. It checks heartbeat freshness, launchd health, localhost services, large logs, production branches, and Git backup risk.

Section 11 added bounded rotation for `/Users/anthony/Automation/heartbeats.jsonl`: rotate above 1,000,000 bytes, retain five archives outside Git at `/Users/anthony/.claude/backups/watchman-heartbeats`, and read retained archives plus the current ledger. It also checks every approved Video Transcriber fallback port and verifies the responding service identity. Browser Shield owns port 8765 today and Video Transcriber answers on 8766; neither can make the other look healthy by accident.

## Verify

```bash
/usr/bin/python3 /Users/anthony/Projects/watchman/test_watchman.py
/usr/bin/python3 /Users/anthony/Projects/watchman/watchman.py --dry-run
```

The dry run must not rotate files, save state, or send notifications. Sandbox-restricted runs can falsely report localhost services as unavailable; use a real local run for final service evidence.

## Privacy and rollback

Heartbeat payloads, notification destinations, and local service data stay outside Git. Revert the Section 11 commit to restore the prior code; retained heartbeat archives remain under `/Users/anthony/.claude/backups/watchman-heartbeats` and are not deleted by a code rollback.

## The Room mothball migration (2026-08-16)

Watchman migrated off The Room's ntfy config as part of the Room mothball (`/Users/anthony/Projects/docs/room-mothball/RECIPE.md`, Section 4 D2, Anthony's decision D2-a = retire). Commit `fc0784b`.

- Watchman now reads its own ntfy settings from `/Users/anthony/Projects/watchman/config/notify.json` (chmod 600, gitignored; committed template at `config/notify.example.json`). It no longer reads `~/Projects/the-room/config/config.json` at runtime.
- There is no fallback to The Room's config — if `notify.json` is missing or unreadable, notification sends fail rather than reading the old path.
- Verified with `--test-notify`: exit 0, `push accepted` on the real phone.
- `state.json` and the heartbeat ledger (`/Users/anthony/Automation/heartbeats.jsonl`) are unaffected by this change — same rotation and archive behavior as before.
- The Room's own 7am ntfy digest was retired with the mothball; watchman's 7:45 report is now the only phone channel for "needs you" items.
- Rollback: `git revert fc0784b` in this repo, then restart the watchman LaunchAgent (see RECIPE.md step D).
