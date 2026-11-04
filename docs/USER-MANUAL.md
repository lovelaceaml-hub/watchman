# Watchman — User Manual

## What you need to do

Nothing. It is already running.

At 3:00 and again at 8:00 each morning it checks the Mac. If everything is fine, you hear nothing. If something
needs you, one message arrives on your phone.

## Reading the message

The message is grouped, most urgent first:

**Failing in a loop** — an always-on service is crashing and being restarted over and over.
This is the most urgent kind, because the app often still *looks* like it works.

**Gone quiet** — a job that normally reports has stopped. Usually it was unloaded, or it
failed in a way that stopped it running at all.

**Schedule missing** — a job's schedule has been removed from the Mac entirely.

**Exited with an error** — a scheduled job ran, but failed.

**Not answering** — one of your local apps (Personal Plaud, the AI Usage dashboard,
the Video Transcriber helper) is not responding.

**Runaway log file** — a file has grown past 25 MB, which almost always means something is
failing in a loop and writing the same error thousands of times.

**Live code not on main** — the code running at a live web address is on a side branch. It
works today, but if the app were ever rebuilt from `main`, members would get an older version.

**Not saved / Not backed up** — projects with changes that exist only on this Mac. Shown as a
single summary line, never one line per project.

## Checking whenever you like

To see the current state without waiting for the morning:

```bash
/usr/bin/python3 ~/Projects/watchman/watchman.py --report
```

That prints everything, including "All clear — nothing needs you."

To check without sending anything to your phone:

```bash
/usr/bin/python3 ~/Projects/watchman/watchman.py --dry-run
```

The last message it sent is always saved at `~/Projects/watchman/data/last-report.txt`.

## When something is reported

Each line says what is wrong in plain language and names the thing. You can hand any line
straight to Claude or Codex — "Watchman says the song-ingest job has gone quiet, please look
into it" — and it has everything needed to start.

## Changing what it watches

Everything adjustable lives in `~/Projects/watchman/config.json`, which has no passwords or
private addresses in it:

- **`expected_intervals_hours`** — how long a job may stay quiet before it is reported. A job
  that runs every five minutes is given an hour; a weekly job is given eight days.
- **`services`** — the local apps it checks are answering.
- **`log_size_mb`** — the size a log has to reach before it is reported. Currently 25 MB.
- **`production_from_main`** — apps whose live code is supposed to come from `main`. Only
  Study Rooms is listed, because the Preaching and Academy Quiz side branches are deliberate
  previews and flagging them would be wrong.
- **`ignore_jobs`** — jobs that are retired and should not be reported as quiet.
- **`heartbeat_failure_ignored_jobs`** — `docs-scout-weekly` and `ai-system-audit` can record
  an optional archive/status warning even when their LaunchAgent completed successfully. Their
  silence, missing schedule, and non-zero LaunchAgent exit are still reported; only that
  non-runtime heartbeat classification is ignored.

After editing, check it still works: `/usr/bin/python3 ~/Projects/watchman/watchman.py --dry-run`

## If it ever seems wrong

Run the tests. They feed it fake failures and confirm it notices:

```bash
cd ~/Projects/watchman && /usr/bin/python3 test_watchman.py
```

All of them should pass (133 as of 2026-11-03). Ask Claude to run them for you: running the
whole set needs your say-so first, under the 2026-10-17 testing rule.

## Where the alert actually goes

Every alert goes to **two** places: a banner on this Mac, and a push to your phone. Both,
every time — not one as a backup for the other.

That is deliberate, and it was learned the hard way. On **July 27, 2026** we tested the phone
leg properly for the first time and found it had never worked: the push server was accepting
every message and returning success, but no phone was subscribed to the topic, so the messages
went nowhere. Watchman had been reporting successful delivery for as long as it had existed.

**The lesson: "the server accepted it" is not "someone saw it."** The Mac banner is the only
leg this program can verify from here, so it always fires.

### If alerts stop reaching your phone

1. Open the **ntfy** app on your iPhone and check you are still subscribed to the topic saved
   under `ntfy` in its own `config/notify.json` (chmod 600, gitignored; template
   `config/notify.example.json`) — see
   `/Users/anthony/Projects/docs/room-mothball/RECIPE.md`.
2. Check iOS hasn't muted notifications for ntfy (Settings → Notifications → ntfy).
3. Ask Claude to send a test — it can confirm the message reached the server, which tells you
   immediately whether the problem is this Mac or the phone.

The heartbeat records which happened. `push accepted` means the server took it;
`PUSH REJECTED (Mac banner only)` means it did not. Neither proves your phone rang — only you
can confirm that.
