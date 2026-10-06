// status: read-only JSON for the Morning Brief and the weekly report.
// GET with scope "status". Job ids, states and times only: no detail text.
import { authorize } from "../_shared/auth.ts";
import { db, loadTokens } from "../_shared/db.ts";
import {
  evaluate,
  type ExpectedRow,
  type JobStateRow,
  type UptimeRow,
} from "../_shared/evaluate.ts";
import { json } from "../_shared/http.ts";

Deno.serve(async (req) => {
  if (req.method !== "GET") return json({ error: "GET only" }, 405);
  let auth;
  try {
    auth = await authorize(req, "status", loadTokens);
  } catch (err) {
    console.error("status: token lookup failed", (err as Error).message);
    return json({ error: "unavailable" }, 503);
  }
  if (!auth.ok) return json({ error: auth.error }, auth.status);

  const sql = db();
  const now = new Date();
  const expected = await sql<ExpectedRow[]>`select * from ops.expected`;
  const states = await sql<JobStateRow[]>`select * from ops.job_state`;
  const uptime = await sql<UptimeRow[]>`select * from ops.uptime`;
  const openGha = await sql<{ job: string; message: string; streak_key: string; last_sent_at: Date }[]>`
    select job, message, streak_key, last_sent_at from ops.alerts where kind = 'gha' and resolved_at is null`;
  const [lastRun] = await sql`select started_at, finished_at, error is not null as failed
                                from ops.runs order by id desc limit 1`;
  const [digest] = await sql`select week_ending, summary from ops.digest order by week_ending desc limit 1`;

  const evaluation = evaluate(now, expected, states, uptime);
  const problems = [
    ...evaluation.issues.map((i) => ({ id: i.id, kind: i.kind, severity: i.severity, message: i.message })),
    ...openGha.map((a) => ({ id: a.job, kind: "gha", severity: "default", message: a.message })),
  ];
  const stateOf = new Map(states.map((s) => [`${s.job}|${s.host}`, s]));
  const mac = stateOf.get("mac-alive|mac");
  return json({
    generated_at: now.toISOString(),
    mac: { last_seen: mac?.last_ts ?? null, quiet: evaluation.macQuiet },
    problems,
    jobs: expected
      .filter((e) => e.state === "active" && ["heartbeat", "log_mtime"].includes(e.evidence))
      .map((e) => {
        const s = stateOf.get(`${e.job}|${e.host}`);
        return {
          id: e.id,
          host: e.host,
          last_status: s?.last_status ?? null,
          last_ts: s?.last_ts ?? null,
          fail_streak: s?.fail_streak ?? 0,
        };
      }),
    uptime: uptime.map((u) => ({ id: u.id, up: u.fail_streak < 2, down_since: u.down_since })),
    unknown_jobs: evaluation.unknownJobs,
    notes: evaluation.digestNotes,
    last_monitor_run: lastRun ?? null,
    last_digest: digest ?? null,
  });
});
