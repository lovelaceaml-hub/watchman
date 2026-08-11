# Watchman

The one thing on this Mac that tells you when something needs you.

## Quick links

- **Website:** none — it runs quietly in the background and messages your phone
- **Status:** Live — installed 26 July 2026, runs at 3:00 and 8:00 every morning
- **See the current state any time:** `/usr/bin/python3 ~/Projects/watchman/watchman.py --report`
- **Docs:** [User Manual](docs/USER-MANUAL.md) · [Setup Guide](docs/SETUP-GUIDE.md) · [Creation Guide](docs/CREATION-GUIDE.md)

## What it does

Twice each morning — at 3:00 and again at 8:00 — it checks this Mac and sends **one** message
to your phone, but only
if something is wrong. **Silence means everything is fine.** It never sends a "nothing to
report" message, because a notification you learn to ignore is worse than none.

It checks seven things:

| Check | What it catches |
|---|---|
| Gone quiet | A scheduled job that has stopped reporting |
| Failing in a loop | An always-on service crashing and restarting over and over |
| Schedule missing | A job whose schedule has been removed or unloaded |
| Exited with an error | A scheduled job whose last run failed |
| Not answering | A local app that should be running and isn't |
| Runaway log file | A log growing out of control because something is failing repeatedly |
| Not saved / not backed up | Work that exists only on this Mac |

It also warns if a live app's code is sitting on a branch instead of `main`.
The shared heartbeat ledger rotates automatically at 1 MB, keeps five dated
archives outside Git in `/Users/anthony/.claude/backups/watchman-heartbeats`,
and reads those archives so a rotation never erases the latest known
health. Services with approved fallback ports are healthy only when their own
identified endpoint answers, so two helpers sharing a port range cannot mask
each other's failure.

## Why it exists

On 26 July 2026 a review found that the Personal Plaud service had crashed and restarted
**over 8,000 times** since 24 July, writing a 2.2 MB error log, and nothing had told you.
The Academy Quiz sync job had been dead for four days. The dashboard meant to show job health
was showing a snapshot from 6 July.

Everything needed to catch all of that already existed — a heartbeat ledger, a notification
channel to your phone. Nothing was joining them together. That is all this is.

## What it costs

Nothing. It uses no AI credits, installs nothing new, and sends through the notification
channel The Room already set up — read at the moment it sends, so no private address is ever
stored in this project.
