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
if something is wrong. **Silence means everything is fine.** A problem is pushed when it is new. Problems you already know about are repeated at most once a day, at low priority, with a count of how many are still waiting. It never sends a "nothing to
report" message, because a notification you learn to ignore is worse than none.

It checks nine things:

| Check | What it catches |
|---|---|
| Gone quiet | A scheduled job that has stopped reporting |
| Failing in a loop | An always-on service crashing and restarting over and over |
| Schedule missing | A job whose schedule has been removed or unloaded |
| Exited with an error | A scheduled job whose last run failed |
| Not answering | A local app that should be running and isn't |
| Runaway log file | A log growing out of control because something is failing repeatedly |
| Not saved / not backed up | Work that exists only on this Mac |
| Out of date on this Mac | Projects missing updates that were merged on GitHub more than a day ago. `scripts/update-projects.sh` brings them up to date where that is safe |
| Storage low | Free space under 20 GB (urgent under 10 GB), so the Mac never fills up mid-task |

A lighter companion job, `com.anthony.watchman-disk`, runs `watchman.py --disk-only`
every 10 minutes and alerts only when free space crosses into a worse level, at most
once an hour while urgent, because on 2026-09-21 free space fell from 8.8 GB to 0.46 GB
within minutes. Levels live in `config.json` (`disk_warn_gb`, `disk_urgent_gb`).
To turn that job off again: `launchctl bootout gui/$(id -u)/com.anthony.watchman-disk`
and move `~/Library/LaunchAgents/com.anthony.watchman-disk.plist` to
`/Users/anthony/Automation/_disabled/`.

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

Nothing. It uses no AI credits and installs nothing new. Since 2026-08-16 it sends through its
own notification config (`config/notify.json`, chmod 600, gitignored) instead of The Room's.

## Cloud monitor (added 2026-10-06)

Watchman now has a cloud half, so a sleeping or broken Mac, a failed cloud job,
or a site that is down still reaches your phone.

- **One list of what should report:** `config/expected.json` (format in
  [docs/HEARTBEAT-SCHEMA.md](docs/HEARTBEAT-SCHEMA.md)). It replaced the
  interval and ignore lists in `config.json`. The weekly Docs Scout and the
  monthly audit now alert after two failed runs in a row instead of never.
- **The beacon:** every 10 minutes `watchman.py --disk-only --beacon` sends the
  jobs that changed, plus "the Mac is alive", to the cloud monitor. It needs
  `config/ops.json` (chmod 600, never in Git; template `config/ops.example.json`)
  and does nothing but log one line until that file exists.
- **The cloud monitor:** schema `ops` and Edge Functions `beat`, `monitor`,
  `notify`, `status` in the existing free Supabase project (code in `supabase/`).
  It checks the schedule, the live church sites and failed GitHub workflows every
  10 minutes, uses the same phone channel, and sends a short digest on Sunday
  evenings. healthchecks.io watches the monitor itself.
- **fleet-health merged in:** Watchman now also checks log files and always-on
  services the way fleet-health did and writes `fleet-status.json` in the same
  shape (during the 7-day side-by-side it writes `fleet-status.watchman.json`).
