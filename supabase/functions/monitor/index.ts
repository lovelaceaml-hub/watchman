// monitor: the cloud evaluator. Called every 10 minutes by pg_cron through
// pg_net with an X-Ops-Token that has scope "monitor". Checks the expected
// schedule against what reported, checks the live sites, polls GitHub
// Actions for failed scheduled runs (every 30 minutes, when GH_ACTIONS_READ
// is set), sends at most one combined ntfy push, writes the Sunday digest,
// and pings healthchecks.io so a dead monitor is noticed too.
//
// Every secret is optional: without NTFY_TOPIC nothing is pushed (alerts are
// still recorded), without GH_ACTIONS_READ GitHub is skipped, without
// HC_PING_MONITOR the self-check ping is skipped.
import { authorize } from "../_shared/auth.ts";
import { db, loadTokens } from "../_shared/db.ts";
import { json } from "../_shared/http.ts";
import { pingHealthchecks, sendPush } from "../_shared/ntfy.ts";
import { digestDue, isQuietHours, pacificParts } from "../_shared/time.ts";
import {
  type AlertRow,
  checkUrl,
  evaluate,
  type ExpectedRow,
  type GhaFailure,
  type Issue,
  type JobStateRow,
  planAlerts,
  pollScheduledFailures,
  type UptimeRow,
} from "../_shared/evaluate.ts";

Deno.serve(async (req) => {
  if (req.method !== "POST") return json({ error: "POST only" }, 405);
  let auth;
  try {
    auth = await authorize(req, "monitor", loadTokens);
  } catch (err) {
    console.error("monitor: token lookup failed", (err as Error).message);
    return json({ error: "unavailable" }, 503);
  }
  if (!auth.ok) return json({ error: auth.error }, auth.status);

  const url = new URL(req.url);
  const forceGha = url.searchParams.get("gha") === "1";
  const dryRun = url.searchParams.get("dry_run") === "1";
  const sql = db();
  const now = new Date();
  const [{ id: runId }] = await sql<{ id: number }[]>`insert into ops.runs default values returning id`;

  try {
    const expected = await sql<ExpectedRow[]>`select * from ops.expected`;

    // 1. Uptime checks, all at once (about 15 fetches, well inside 150 s).
    const uptimeEntries = expected.filter((e) => e.evidence === "uptime" && e.state === "active");
    const anonKey = Deno.env.get("SUPABASE_ANON_KEY");
    const checks = await Promise.all(uptimeEntries.map((e) => checkUrl(e, fetch, anonKey)));
    for (const c of checks) {
      const entry = uptimeEntries.find((e) => e.id === c.id)!;
      await sql`
        insert into ops.uptime as u (id, url, last_checked_at, last_ok_at, last_status_code, last_error,
                                     fail_streak, down_since, checks_total, checks_ok)
        values (${c.id}, ${String(entry.spec.url)}, ${now}, ${c.ok ? now : null}, ${c.status}, ${c.error},
                ${c.ok ? 0 : 1}, ${c.ok ? null : now}, 1, ${c.ok ? 1 : 0})
        on conflict (id) do update set
          url = excluded.url,
          last_checked_at = excluded.last_checked_at,
          last_ok_at = coalesce(excluded.last_ok_at, u.last_ok_at),
          last_status_code = excluded.last_status_code,
          last_error = excluded.last_error,
          fail_streak = case when ${c.ok} then 0 else u.fail_streak + 1 end,
          down_since = case when ${c.ok} then null else coalesce(u.down_since, excluded.down_since) end,
          checks_total = u.checks_total + 1,
          checks_ok = u.checks_ok + excluded.checks_ok`;
    }

    // 2. GitHub Actions: every 30 minutes, only with a token.
    const ghToken = Deno.env.get("GH_ACTIONS_READ");
    const ghaEntries = expected.filter((e) => e.evidence === "gha_run" && e.state === "active");
    const minute = pacificParts(now).minute;
    const pollGha = Boolean(ghToken) && ghaEntries.length > 0 && (forceGha || minute % 30 < 10);
    let ghaFailures: GhaFailure[] = [];
    let ghaNote = ghToken ? (pollGha ? "polled" : "not this run") : "GH_ACTIONS_READ not set";
    if (pollGha) {
      try {
        for (const e of ghaEntries) {
          ghaFailures.push(...await pollScheduledFailures(ghToken!, String(e.spec.owner ?? ""), fetch, now));
        }
      } catch (err) {
        ghaNote = `poll failed: ${(err as Error).message}`;
        ghaFailures = [];
      }
    }

    // 3. Evaluate.
    const states = await sql<JobStateRow[]>`select * from ops.job_state`;
    const uptime = await sql<UptimeRow[]>`select * from ops.uptime`;
    const evaluation = evaluate(now, expected, states, uptime, ghaFailures);
    const issues: Issue[] = evaluation.issues;

    const openAlerts = await sql<AlertRow[]>`select * from ops.alerts where resolved_at is null`;
    if (!pollGha || ghaNote.startsWith("poll failed")) {
      // Between polls a failed workflow is still failed: carry it forward.
      for (const a of openAlerts.filter((a) => a.kind === "gha")) {
        issues.push({
          id: a.job, kind: "gha", severity: "default", message: a.message, streakKey: a.streak_key,
          since: new Date(a.last_sent_at ?? now), remind: true,
        });
      }
    }
    const pendingRecovered = await sql<AlertRow[]>`
      select * from ops.alerts where resolved_at is not null and not recovered_notified`;

    // 4. Plan and send one combined push.
    const quiet = isQuietHours(now);
    const plan = planAlerts(now, quiet, issues, openAlerts, pendingRecovered);
    let pushed: { sent: boolean; reason?: string } = { sent: false, reason: "nothing to send" };
    if (!dryRun && (plan.send.length || plan.recoveredNotes.length)) {
      pushed = await sendPush({
        title: plan.title,
        message: plan.body,
        priority: plan.send.length ? plan.priority : "default",
        tags: plan.send.length ? "rotating_light" : "white_check_mark",
      });
    }

    if (!dryRun) {
      for (const i of plan.newIssues) {
        await sql`
          insert into ops.alerts (job, kind, streak_key, severity, message, last_sent_at, send_count, delivered)
          values (${i.id}, ${i.kind}, ${i.streakKey}, ${i.severity}, ${i.message}, ${now}, 1, ${pushed.sent})
          on conflict (job, kind, streak_key) do update set
            resolved_at = null, recovered_notified = false, message = excluded.message,
            last_sent_at = excluded.last_sent_at, send_count = ops.alerts.send_count + 1,
            delivered = ops.alerts.delivered or excluded.delivered`;
      }
      for (const i of plan.reminders) {
        await sql`
          update ops.alerts set last_sent_at = ${now}, send_count = send_count + 1, message = ${i.message},
                 delivered = delivered or ${pushed.sent}
           where job = ${i.id} and kind = ${i.kind} and streak_key = ${i.streakKey}`;
      }
      for (const a of plan.resolve) {
        // Announce later (outside quiet hours) only if the problem was ever pushed.
        const announced = plan.recoveredNotes.some((r) => r.id === a.id);
        await sql`
          update ops.alerts set resolved_at = ${now},
                 recovered_notified = ${announced || !a.delivered}
           where id = ${a.id}`;
      }
      for (const a of plan.recoveredNotes) {
        await sql`update ops.alerts set recovered_notified = true where id = ${a.id}`;
      }
    }

    // 5. Sunday digest (17:30 Pacific, once per week).
    let digest = "not due";
    const today = pacificParts(now).date;
    if (digestDue(now)) {
      const [exists] = await sql`select 1 from ops.digest where week_ending = ${today}`;
      if (!exists) {
        digest = await writeDigest(sql, now, today, expected, evaluation, dryRun);
      } else {
        digest = "already sent";
      }
    }

    const hc = dryRun ? "skipped (dry run)" : await pingHealthchecks(false);
    await sql`
      update ops.runs set finished_at = now(), issues = ${issues.length}, sent = ${pushed.sent}
       where id = ${runId}`;
    return json({
      ok: true,
      issues: issues.length,
      new: plan.newIssues.length,
      reminders: plan.reminders.length,
      resolved: plan.resolve.length,
      push: pushed.sent ? "sent" : pushed.reason,
      quiet_hours: quiet,
      uptime_checked: checks.length,
      github: ghaNote,
      digest,
      healthchecks: hc,
    });
  } catch (err) {
    const message = (err as Error).message.slice(0, 300);
    console.error("monitor: run failed", message);
    await sql`update ops.runs set finished_at = now(), error = ${message} where id = ${runId}`.catch(() => {});
    await pingHealthchecks(true);
    return json({ ok: false, error: "monitor run failed; see ops.runs" }, 500);
  }
});

// deno-lint-ignore no-explicit-any
async function writeDigest(sql: any, now: Date, weekEnding: string, expected: ExpectedRow[],
  evaluation: ReturnType<typeof evaluate>, dryRun: boolean): Promise<string> {
  const jobs = await sql`
    with w as (
      select job, host, status, ts,
             extract(epoch from ts - lag(ts) over (partition by job, host order by ts)) / 3600 as gap_h
        from ops.beats where ts > now() - interval '7 days'
    )
    select job, host,
           count(*) filter (where status in ('ok','warn'))::int as runs,
           count(*) filter (where status = 'fail')::int as failures,
           count(*) filter (where status = 'warn')::int as warns,
           round(coalesce(max(gap_h), 0)::numeric, 1)::float as longest_gap_h
      from w group by job, host order by job, host`;
  const uptime = await sql`
    select id, url, checks_total, checks_ok,
           case when checks_total > 0 then round(100.0 * checks_ok / checks_total, 2)::float end as pct
      from ops.uptime order by id`;
  const paused = expected.filter((e) => e.state === "paused").map((e) => e.id);
  const failing = (jobs as { job: string; failures: number }[]).filter((j) => j.failures > 0);
  const lowUptime = (uptime as { id: string; pct: number | null }[]).filter((u) => u.pct !== null && u.pct < 99.5);
  const lines = [
    `Week ending ${weekEnding}.`,
    failing.length ? `Failures: ${failing.map((j) => `${j.job} (${j.failures})`).join(", ")}.` : "No failures.",
    lowUptime.length ? `Uptime under 99.5%: ${lowUptime.map((u) => `${u.id} ${u.pct}%`).join(", ")}.` : "All sites at or above 99.5%.",
  ];
  if (evaluation.digestNotes.length) lines.push(...evaluation.digestNotes);
  if (evaluation.unknownJobs.length) lines.push(`Unknown jobs (add to expected.json): ${evaluation.unknownJobs.join(", ")}.`);
  if (paused.length) lines.push(`Paused on purpose: ${paused.join(", ")}.`);
  const summary = lines.join("\n");
  if (dryRun) return "due (dry run)";
  await sql`
    insert into ops.digest (week_ending, summary, body)
    values (${weekEnding}, ${summary}, ${sql.json({
      jobs, uptime, notes: evaluation.digestNotes, unknown: evaluation.unknownJobs, paused,
      open_issues: evaluation.issues.map((i) => ({ id: i.id, kind: i.kind, message: i.message })),
      generated_at: now.toISOString(),
    })})
    on conflict (week_ending) do nothing`;
  await sql`update ops.uptime set checks_total = 0, checks_ok = 0, counters_since = now()`;
  const pushed = await sendPush({ title: "Weekly ops digest", message: summary, priority: "low", tags: "memo" });
  return pushed.sent ? "sent" : `stored (${pushed.reason})`;
}
