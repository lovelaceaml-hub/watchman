# Heartbeat schema (v1) and the expected-schedule manifest

One contract for every scheduled job, wherever it runs: the Mac, GitHub Actions,
the Signal VM, Firebase scheduled functions, Vercel crons, Apps Script, Claude
routines. Jobs send a **beat**; the cloud monitor compares beats with
**config/expected.json** and pushes one phone message when something needs
Anthony. Silence still means healthy.

Machine-readable versions: `config/heartbeat.schema.json` (beats) and
`config/expected.schema.json` (manifest). Both are checked by `test_watchman.py`.

## 1. Where beats go

```
POST https://cvuwdlmlukepwfffpgdu.supabase.co/functions/v1/beat
Content-Type: application/json
X-Ops-Token: <token with scope beat>
```

Body: one beat, or `{"beats": [ ... ]}` with 1 to 200 beats.

| Caller | Token (secret name) | May claim host |
|---|---|---|
| Mac (`watchman.py --beacon`) | `token` in `config/ops.json` (OPS_TOKEN_MAC) | `mac` |
| GitHub Actions, Firebase, Vercel, Apps Script, Signal VM | `OPS_TOKEN_CLOUD` | `gha`, `vm`, `firebase`, `vercel`, `apps-script`, `supabase` |
| Claude routines (Morning Brief, weekly report) | `OPS_TOKEN_ROUTINE` | `routine` |

The URL comes from `OPS_BEAT_URL`. A beat step must be a **no-op with a log line**
when `OPS_BEAT_URL` or the token is unset, so nothing breaks before secrets exist.

## 2. The beat

```json
{
  "v": 1,
  "job": "church-cloud-backup",
  "host": "gha",
  "status": "ok",
  "ts": "2026-10-06T10:34:39Z",
  "run_id": "36527443116",
  "duration_s": 412,
  "detail": "6/6 sets green"
}
```

| Field | Rule |
|---|---|
| `v` | Required. Always `1`. |
| `job` | Required. `^[a-z0-9][a-z0-9-]{1,63}$`. Should match a manifest entry's `job` (default: its `id`) on the same `host`. Unknown jobs are stored and listed in the Sunday digest, never paged. |
| `host` | Required. `mac`, `gha`, `vm`, `firebase`, `vercel`, `apps-script`, `routine`, `supabase`. The same job name on two hosts is two different things (useful while a job runs on the Mac and in the cloud side by side). |
| `status` | Required. `start` (began), `ok`, `warn` (ran, an optional leg degraded: digest only, never a page), `fail`. |
| `ts` | Required. RFC 3339 with `Z` or an offset. Naive times are rejected. More than 10 minutes in the future is rejected. |
| `run_id` | Optional, up to 64 characters (for GitHub: `${{ github.run_id }}`). |
| `duration_s` | Optional number of seconds. |
| `detail` | Optional, up to 140 characters, plain text. **Dropped server-side** unless the manifest entry says `"detail": "allow"`. |
| `source` | Set by the Mac beacon only: `ledger` (relayed from the heartbeat ledger) or `beacon` (`mac-alive`, `mac-services`). |

Privacy: jobs that touch OptimuMedicine, money or member data use neutral ids
(`work-ingest`, `work-deposits`, `work-insights`, `work-filepull`) and
`detail: "drop"`. A beat is a job id, a status and a time. No PHI, file names or
counts from work folders ever leave the Mac.

Response: `{"accepted": n, "unknown": ["job (host)"], "rejected": [{"index": i, "reason": "..."}]}`.
HTTP 200 when at least one beat was accepted, 400 when none, 401 for a missing or
wrong token, 403 for a token without the scope.

### Copy-paste beat steps

GitHub Actions (last step of a scheduled job):

```yaml
      - name: Ops beat
        if: always()
        env:
          OPS_BEAT_URL: ${{ secrets.OPS_BEAT_URL }}
          OPS_TOKEN_CLOUD: ${{ secrets.OPS_TOKEN_CLOUD }}
          JOB_STATUS: ${{ job.status }}
        run: |
          if [ -z "${OPS_BEAT_URL:-}" ] || [ -z "${OPS_TOKEN_CLOUD:-}" ]; then
            echo "ops beat skipped: OPS_BEAT_URL or OPS_TOKEN_CLOUD not set"; exit 0; fi
          status=ok; [ "$JOB_STATUS" = "success" ] || status=fail
          body=$(printf '{"v":1,"job":"%s","host":"gha","status":"%s","ts":"%s","run_id":"%s"}' \
            "church-cloud-backup" "$status" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$GITHUB_RUN_ID")
          curl -sS --max-time 20 -o /dev/null -w 'ops beat HTTP %{http_code}\n' \
            -H 'Content-Type: application/json' -H "X-Ops-Token: $OPS_TOKEN_CLOUD" \
            -d "$body" "$OPS_BEAT_URL" || echo "ops beat failed (ignored)"
```

Node (Firebase scheduled function, Vercel cron route):

```js
async function opsBeat(job, host, status, detail) {
  const url = process.env.OPS_BEAT_URL, token = process.env.OPS_TOKEN_CLOUD;
  if (!url || !token) { console.log('ops beat skipped: not configured'); return; }
  try {
    await fetch(url, { method: 'POST', signal: AbortSignal.timeout(10000),
      headers: { 'Content-Type': 'application/json', 'X-Ops-Token': token },
      body: JSON.stringify({ v: 1, job, host, status, ts: new Date().toISOString(), ...(detail ? { detail } : {}) }) });
  } catch (e) { console.log('ops beat failed (ignored)', e.name); }
}
```

Apps Script:

```js
function opsBeat_(job, status) {
  var p = PropertiesService.getScriptProperties();
  var url = p.getProperty('OPS_BEAT_URL'), token = p.getProperty('OPS_TOKEN_CLOUD');
  if (!url || !token) { console.log('ops beat skipped: not configured'); return; }
  UrlFetchApp.fetch(url, { method: 'post', contentType: 'application/json', muteHttpExceptions: true,
    headers: { 'X-Ops-Token': token },
    payload: JSON.stringify({ v: 1, job: job, host: 'apps-script', status: status, ts: new Date().toISOString() }) });
}
```

Long jobs that can hang (My Memo, the cloud backup) should send `start` first and
`ok` or `fail` at the end; the manifest's `start_timeout_minutes` turns "started,
never finished" into an alert.

## 3. The manifest (`config/expected.json`)

One entry per thing that should report. The Mac Watchman reads it directly; the
cloud monitor reads the same entries from `ops.expected` (synced by the
`Manifest and tests` workflow, or by `scripts/manifest-sync-sql.py`). Mac-only
fields (`path`, `notes`) never leave the Mac.

| Field | Meaning |
|---|---|
| `id` | Unique key. |
| `job` | Name the beats carry (default `id`). `(job, host)` is unique. |
| `ledger_job` | Mac only: the name in `~/Automation/heartbeats.jsonl` when it differs (for example `om-reporting-base-ingest` for `work-ingest`). |
| `host` | Where it runs. |
| `label` | Mac LaunchAgent label (schedule-missing check, fleet-status.json). |
| `evidence` | `heartbeat`, `log_mtime` (Mac log file mtime, relayed by the beacon), `process` (Mac KeepAlive service; rolled up into `mac-services`), `uptime` (the monitor fetches `url`), `gha_run` (the monitor reads the GitHub Actions API), `dated` (`rotate_by`), `manual`, `external` (watched by healthchecks.io), `none`. |
| `state` | `active` alerts; `paused` and `retired` never alert; `planned` is ignored until the shipping lane switches it to `active`. |
| `severity` | `high`, `default`, or `digest` (listed in the Sunday digest, never paged). |
| `schedule` | `{cron, tz}` for people; the rules use the limits below. |
| `interval_minutes`, `grace_minutes`, `max_silence_hours` | Silence limit = `max_silence_hours`, else `interval_minutes + grace_minutes`. |
| `escalate_after_hours` | `mac-alive` only: default priority at the limit, high from here. |
| `fail_threshold` | Consecutive `fail` beats before an alert (2 for the weekly Docs Scout and the monthly audit). |
| `start_timeout_minutes` | A `start` with no finish inside this window is an alert. |
| `detail` | `allow` keeps beat detail; `drop` (default) discards it. |
| `needs_mac` | Suppressed while `mac-alive` is late: one "Mac quiet" line instead of many. |
| `url`, `expect`, `expect_status`, `expect_marker`, `auth` | Uptime checks (`expect: "down"` = alert in the digest while a retired site still answers). |
| `owner`, `repo`, `workflow` | GitHub Actions polling. |
| `fleet` | Force in or out of `fleet-status.json` (default: Mac entries with a label that are not retired). |

To ship a planned job: send its beats, then set its entry to `"state": "active"`
in a PR. Switching to active resets its "never reported" clock.

## 4. Alert rules (the `monitor` function, every 10 minutes)

- Gone quiet: no beat within the silence limit (for `needs_mac` jobs only while the Mac itself is reporting).
- Mac quiet: `mac-alive` late by 6 hours (high at 12 hours). One line, repeated once a day.
- Failing: `fail_threshold` consecutive `fail` beats. One message per failure streak, a daily reminder while still broken, a "back to normal" note when it recovers.
- Started, never finished: `start` older than `start_timeout_minutes`.
- Site down: 2 failed checks in a row (20 minutes); high after 60 minutes down.
- Scheduled workflow failed: latest completed scheduled run per workflow concluded `failure`, `timed_out` or `startup_failure` (needs `GH_ACTIONS_READ`; polled every 30 minutes).
- Key due for rotation: 14 days before `rotate_by` (once), in the digest from 45 days.
- Quiet hours 22:00 to 07:00 Pacific: priority `min`, except `high` items failing for at least an hour. "Back to normal" notes wait until morning.
- Sunday 17:30 Pacific: weekly digest to the phone (low priority) and into `ops.digest`.

Every run pings healthchecks.io (`HC_PING_MONITOR`), so a dead monitor is noticed
too. Without `NTFY_TOPIC` nothing is pushed but alerts are still recorded.

## 5. Other endpoints

| Function | Method | Scope | Use |
|---|---|---|---|
| `beat/expected` | POST | `manifest` | Replace `ops.expected` with the manifest (the workflow sends `config/expected.json`). |
| `notify` | POST | `notify` | `{"event","title","message","url?"}`: routines and cloud jobs reach the phone without holding the ntfy topic. 20 an hour per token; `min` priority in quiet hours unless `event` is `failure`. |
| `status` | GET | `status` | Read-only JSON (problems, jobs, uptime, last digest) for the Morning Brief and weekly report. No detail text. |
| `monitor` | POST | `monitor` | Called by pg_cron. `?dry_run=1` skips pushes and alert writes; `?gha=1` forces a GitHub poll. |
