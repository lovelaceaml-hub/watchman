# Watchman — Setup Guide

It is already installed on this Mac. This page is for reinstalling it, moving it to another
Mac, or turning it off.

## Reinstall

```bash
bash ~/Projects/watchman/scripts/install.sh
```

Safe to run repeatedly. It refuses to schedule anything if the check does not run cleanly
first, so a broken install cannot end up silently scheduled.

## Check it is loaded

```bash
launchctl print gui/501/com.anthony.watchman | grep -E "state|runs"
```

`state = not running` is correct — it is a scheduled job, so it only exists while it runs.

## Turn it off

```bash
launchctl bootout gui/501/com.anthony.watchman
rm ~/Library/LaunchAgents/com.anthony.watchman.plist
```

## Change the time

Edit `launchagent/com.anthony.watchman.plist` (`Hour` and `Minute`), then reinstall.

3:00 was chosen so the Morning Brief (which runs around 4 AM) reads a fresh health report
rather than yesterday's. The trade-off: the 7 AM prayer gathering and the 7:30 Academy Quiz
sync run *after* the check, so a failure in either is reported the following morning.

## Requirements

- macOS with `/usr/bin/python3` (the built-in one — verified on Python 3.9.6)
- `curl` (built in)
- No packages to install. Everything used is in Python's standard library.

## How the phone message works

Watchman does not own a notification channel. At the moment it needs to send, it reads the
ntfy settings out of `~/Projects/the-room/config/config.json` — which is deliberately kept out
of version control — and posts there. Nothing private is ever copied into this project.

If The Room's notification setting is ever turned off, Watchman falls back to a notification
on the Mac itself rather than failing silently.

**One thing worth knowing:** the Python installed from python.org on this Mac cannot verify
HTTPS certificates (`CERTIFICATE_VERIFY_FAILED`), so Watchman sends through `curl`, which uses
the system's own trust store. If another tool on this Mac ever fails to reach an https address
from Python, that is the reason — the fix is to run *Install Certificates.command* inside
`/Applications/Python 3.13/`.
