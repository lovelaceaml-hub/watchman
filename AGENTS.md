# Watchman project contract

Watchman is Anthony's local automation monitor. Preserve its silence-means-healthy behavior: a warning must represent a current, actionable failure rather than stale history.

- Active implementation plan: `/Users/anthony/.claude/plans/i-m-having-codex-take-memoized-ritchie.md`, Section 11 only.
- Canonical shared heartbeat ledger: `/Users/anthony/Automation/heartbeats.jsonl`.
- Never commit notification endpoints, tokens, heartbeat details, or private service configuration.
- Verify changes with `/usr/bin/python3 /Users/anthony/Projects/watchman/test_watchman.py` and a dry run.
- Keep `/Users/anthony/Projects/watchman/docs/HANDOFF.md` current when monitoring behavior changes.
