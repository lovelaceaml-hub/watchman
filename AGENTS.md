# Watchman

## Direct approvals (2026-11-25)

Treat user-configured procedures below as defaults. Anthony's direct request or simple approval covers the action and its normal steps, including any clear exception. Carry it across turns and handoffs without asking again or requiring a particular phrase or approval page. Prefer focused tests. A direct request or simple approval for a full suite covers that run. Use the actual approval scope and report any tool or access limit that remains.

Anthony's local automation monitor. The LaunchAgents `com.anthony.watchman` (3:00 and 8:00 AM) and `com.anthony.watchman-disk` (every 10 minutes) check this Mac and push one phone message only when something needs him. No website. Repo: https://github.com/lovelaceaml-hub/watchman (private).
Current status and next steps: docs/HANDOFF.md.

## Read first

- README.md
- docs/HANDOFF.md
- docs/CREATION-GUIDE.md

## Check your work

- `/usr/bin/python3 test_watchman.py`
- `/usr/bin/python3 watchman.py --dry-run` (it must not rotate files, save state or send notifications)
- Sandboxed runs can falsely report localhost services as down; use a real local run for final service evidence.

## Rules for this project

- Silence means healthy. A warning must be a current, actionable failure, never stale history, and there is never a "nothing to report" message.
- The shared heartbeat ledger is `/Users/anthony/Automation/heartbeats.jsonl`. Its rotated archives live outside Git in `/Users/anthony/.claude/backups/watchman-heartbeats`; a code rollback must not delete them.
- The `.gitignore` is an allow-list. Never commit notification endpoints, tokens, heartbeat details, `data/` or private service configuration.
- Notification settings come only from `config/notify.json` (chmod 600, git-ignored; the committed template is `config/notify.example.json`). There is no fallback to The Room's old config.
