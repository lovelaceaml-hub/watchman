# Watchman

Shared defaults: `~/.claude/INSTRUCTIONS.md`

## Read first

- `README.md`
- `docs/HANDOFF.md`
- `docs/CREATION-GUIDE.md`

## Check your work

- `/usr/bin/python3 test_watchman.py`
- `/usr/bin/python3 watchman.py --dry-run` (dry-run skips file rotation, state writes, and notifications)
- Sandboxed runs can falsely report localhost services as down; use a real local run for final service evidence.

## Project conventions

- Silence means healthy: warnings report current, actionable failures rather than stale history or "nothing to report" messages.
- The shared heartbeat ledger is `/Users/anthony/Automation/heartbeats.jsonl`. Its rotated archives live outside Git in `/Users/anthony/.claude/backups/watchman-heartbeats` and stay preserved across code rollbacks.
- The `.gitignore` is an allow-list, keeping notification endpoints, tokens, heartbeat details, `data/`, and private service configuration out of Git.
- Notification settings come from `config/notify.json` (`chmod 600`, git-ignored; template in `config/notify.example.json`), with no fallback to The Room's old config.
