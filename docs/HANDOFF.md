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
