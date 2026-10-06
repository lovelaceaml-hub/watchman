// The alert rules (spec section 1.5), as pure functions so they can be
// tested without a database or a network.
import { humanize, minutesBetween } from "./time.ts";
import type { Priority } from "./ntfy.ts";

export interface ExpectedRow {
  id: string;
  job: string;
  host: string;
  evidence: string;
  state: string;
  severity: string;
  interval_minutes: number | null;
  grace_minutes: number | null;
  max_silence_hours: number | string | null;
  escalate_after_hours: number | string | null;
  fail_threshold: number;
  start_timeout_minutes: number | null;
  needs_mac: boolean;
  rotate_by: string | Date | null;
  activated_at: string | Date;
  spec: Record<string, unknown>;
}

export interface JobStateRow {
  job: string;
  host: string;
  last_status: string;
  last_ts: string | Date;
  last_ok_ts: string | Date | null;
  last_fail_ts: string | Date | null;
  last_start_ts: string | Date | null;
  fail_streak: number;
  known: boolean;
}

export interface UptimeRow {
  id: string;
  url: string;
  fail_streak: number;
  down_since: string | Date | null;
  last_status_code: number | null;
  last_error: string | null;
  checks_total?: number;
  checks_ok?: number;
}

export interface GhaFailure {
  repo: string;
  workflow: string;
  runId: string;
  at: string;
}

export type IssueKind = "mac-quiet" | "silent" | "failing" | "stuck" | "down" | "gha" | "rotate";

export interface Issue {
  id: string;
  kind: IssueKind;
  severity: "high" | "default" | "digest";
  message: string;
  streakKey: string;
  since: Date;
  remind: boolean;
}

export interface Evaluation {
  issues: Issue[];
  macQuiet: boolean;
  digestNotes: string[];
  unknownJobs: string[];
}

const HEADINGS: Record<IssueKind, string> = {
  "mac-quiet": "Mac quiet",
  "down": "Site down",
  "failing": "Reported a failure",
  "stuck": "Started, never finished",
  "silent": "Gone quiet",
  "gha": "Scheduled workflow failed",
  "rotate": "Key or token due for rotation",
};
export const KIND_ORDER = Object.keys(HEADINGS) as IssueKind[];

const toDate = (v: string | Date) => (v instanceof Date ? v : new Date(v));
const num = (v: number | string | null | undefined) => (v === null || v === undefined ? null : Number(v));

export function silenceLimitMinutes(e: ExpectedRow): number | null {
  const max = num(e.max_silence_hours);
  if (max !== null) return max * 60;
  if (e.interval_minutes !== null && e.interval_minutes !== undefined) {
    return e.interval_minutes + (e.grace_minutes ?? 0);
  }
  return null;
}

function hostOf(url: string): string {
  try {
    const u = new URL(url);
    return u.pathname === "/" ? u.host : `${u.host}${u.pathname}`;
  } catch {
    return url;
  }
}

export function evaluate(
  now: Date,
  expected: ExpectedRow[],
  states: JobStateRow[],
  uptime: UptimeRow[],
  ghaFailures: GhaFailure[] = [],
): Evaluation {
  const issues: Issue[] = [];
  const digestNotes: string[] = [];
  const stateOf = new Map(states.map((s) => [`${s.job}|${s.host}`, s]));
  const uptimeOf = new Map(uptime.map((u) => [u.id, u]));

  // The Mac itself: one "Mac quiet" line instead of a storm of gone-quiet jobs.
  let macQuiet = false;
  const macEntry = expected.find((e) => e.id === "mac-alive" && e.state === "active");
  if (macEntry) {
    const st = stateOf.get(`${macEntry.job}|${macEntry.host}`);
    const ref = st ? toDate(st.last_ts) : toDate(macEntry.activated_at);
    const limit = silenceLimitMinutes(macEntry) ?? 360;
    const quietFor = minutesBetween(ref, now);
    if (quietFor > limit) {
      macQuiet = true;
      const escalate = num(macEntry.escalate_after_hours);
      issues.push({
        id: "mac-alive",
        kind: "mac-quiet",
        severity: escalate !== null && quietFor >= escalate * 60 ? "high" : "default",
        message: st
          ? `The Mac has been quiet for ${humanize(quietFor)}; its jobs are not being judged until it is back`
          : `The Mac has not checked in since monitoring started ${humanize(quietFor)} ago`,
        streakKey: st ? toDate(st.last_ts).toISOString() : "never",
        since: new Date(ref.getTime() + limit * 60000),
        remind: true,
      });
    }
  }

  for (const e of expected) {
    if (e.state !== "active" || e.id === "mac-alive") continue;

    if (e.evidence === "heartbeat" || e.evidence === "log_mtime") {
      if (e.needs_mac && macQuiet) continue;
      const st = stateOf.get(`${e.job}|${e.host}`);
      const limit = silenceLimitMinutes(e);
      if (limit !== null) {
        const ref = st ? toDate(st.last_ts) : toDate(e.activated_at);
        const quietFor = minutesBetween(ref, now);
        if (quietFor > limit) {
          issues.push({
            id: e.id,
            kind: "silent",
            severity: e.severity as Issue["severity"],
            message: st
              ? `${e.id} has not reported in ${humanize(quietFor)} (expected at least every ${humanize(limit)})`
              : `${e.id} has never reported (expected within ${humanize(limit)})`,
            streakKey: st ? toDate(st.last_ts).toISOString() : `never:${toDate(e.activated_at).toISOString()}`,
            since: new Date(ref.getTime() + limit * 60000),
            remind: true,
          });
          continue;
        }
      }
      if (!st) continue;
      if (st.last_status === "start" && e.start_timeout_minutes && st.last_start_ts) {
        const started = toDate(st.last_start_ts);
        const running = minutesBetween(started, now);
        if (running > e.start_timeout_minutes) {
          issues.push({
            id: e.id,
            kind: "stuck",
            severity: e.severity as Issue["severity"],
            message: `${e.id} started ${humanize(running)} ago and never reported finishing`,
            streakKey: started.toISOString(),
            since: new Date(started.getTime() + e.start_timeout_minutes * 60000),
            remind: true,
          });
        }
        continue;
      }
      if (st.last_status === "fail" && st.fail_streak >= (e.fail_threshold || 1)) {
        const runs = st.fail_streak === 1 ? "its last run" : `its last ${st.fail_streak} runs`;
        issues.push({
          id: e.id,
          kind: "failing",
          severity: e.severity as Issue["severity"],
          message: `${e.id} reported a failure on ${runs}`,
          streakKey: `after:${st.last_ok_ts ? toDate(st.last_ok_ts).toISOString() : "none"}`,
          since: st.last_fail_ts ? toDate(st.last_fail_ts) : toDate(st.last_ts),
          remind: true,
        });
        continue;
      }
      if (st.last_status === "warn") digestNotes.push(`${e.id}: last run reported a warning`);
      continue;
    }

    if (e.evidence === "uptime") {
      const u = uptimeOf.get(e.id);
      if (!u) continue;
      const url = String(e.spec.url ?? u.url);
      if ((e.spec.expect ?? "up") === "down") {
        if (u.last_status_code === 200) digestNotes.push(`${hostOf(url)} still answers although it was retired`);
        continue;
      }
      if (u.fail_streak >= 2 && u.down_since) {
        const downSince = toDate(u.down_since);
        const downFor = minutesBetween(downSince, now);
        const reason = u.last_status_code ? `HTTP ${u.last_status_code}` : (u.last_error ?? "no answer");
        issues.push({
          id: e.id,
          kind: "down",
          severity: e.severity === "digest" ? "digest" : downFor >= 60 ? "high" : "default",
          message: `${hostOf(url)} is not answering correctly (${reason}) for ${humanize(downFor)}`,
          streakKey: downSince.toISOString(),
          since: downSince,
          remind: true,
        });
      }
      continue;
    }

    if (e.evidence === "dated" && e.rotate_by) {
      const due = toDate(e.rotate_by);
      const daysLeft = Math.floor((due.getTime() - now.getTime()) / 86400000);
      if (daysLeft <= 14) {
        issues.push({
          id: e.id,
          kind: "rotate",
          severity: "default",
          message: daysLeft < 0
            ? `${e.id} was due for rotation ${-daysLeft} days ago`
            : `${e.id} is due for rotation in ${daysLeft} days`,
          streakKey: due.toISOString().slice(0, 10),
          since: now,
          remind: false,
        });
      } else if (daysLeft <= 45) {
        digestNotes.push(`${e.id} is due for rotation on ${due.toISOString().slice(0, 10)}`);
      }
    }
  }

  for (const f of ghaFailures) {
    issues.push({
      id: `gha:${f.repo}/${f.workflow}`,
      kind: "gha",
      severity: "default",
      message: `${f.repo}: scheduled workflow "${f.workflow}" failed on its latest run`,
      streakKey: f.runId,
      since: new Date(f.at),
      remind: true,
    });
  }

  const unknownJobs = states.filter((s) => !s.known).map((s) => `${s.job} (${s.host})`).sort();
  return { issues, macQuiet, digestNotes, unknownJobs };
}

// ------------------------------------------------------------- alert planning

export interface AlertRow {
  id: number;
  job: string;
  kind: string;
  streak_key: string;
  severity: string;
  message: string;
  last_sent_at: string | Date | null;
  resolved_at: string | Date | null;
  recovered_notified: boolean;
  delivered: boolean;
}

export interface Plan {
  send: Issue[]; // new streaks and daily reminders, in report order
  newIssues: Issue[];
  reminders: Issue[];
  resolve: AlertRow[]; // open alerts whose problem is gone
  recoveredNotes: AlertRow[]; // resolved alerts to announce now
  title: string;
  body: string;
  priority: Priority;
}

const DAY_MS = 24 * 60 * 60 * 1000;

export function planAlerts(
  now: Date,
  quiet: boolean,
  issues: Issue[],
  openAlerts: AlertRow[],
  pendingRecovered: AlertRow[],
): Plan {
  const pageable = issues.filter((i) => i.severity !== "digest");
  const openByKey = new Map(openAlerts.map((a) => [`${a.job}|${a.kind}|${a.streak_key}`, a]));
  const live = new Set(pageable.map((i) => `${i.id}|${i.kind}|${i.streakKey}`));

  const newIssues: Issue[] = [];
  const reminders: Issue[] = [];
  for (const issue of pageable) {
    const open = openByKey.get(`${issue.id}|${issue.kind}|${issue.streakKey}`);
    if (!open) {
      newIssues.push(issue);
    } else if (issue.remind && open.last_sent_at && now.getTime() - toDate(open.last_sent_at).getTime() >= DAY_MS) {
      reminders.push(issue);
    }
  }
  const resolve = openAlerts.filter((a) => !live.has(`${a.job}|${a.kind}|${a.streak_key}`));
  // "Back to normal" notes wait until quiet hours end.
  const recoveredNotes = quiet ? [] : [...pendingRecovered, ...resolve].filter((a) => a.delivered);

  const send = [...newIssues, ...reminders].sort(
    (a, b) => KIND_ORDER.indexOf(a.kind) - KIND_ORDER.indexOf(b.kind),
  );
  const lines: string[] = [];
  for (const kind of KIND_ORDER) {
    const items = send.filter((i) => i.kind === kind);
    if (!items.length) continue;
    lines.push(`${HEADINGS[kind]}:`);
    for (const i of items) lines.push(`  • ${i.message}${reminders.includes(i) ? " (still)" : ""}`);
    lines.push("");
  }
  if (recoveredNotes.length) {
    lines.push("Back to normal:");
    for (const a of recoveredNotes) lines.push(`  • ${a.job}`);
  }

  const anyHigh = send.some((i) => i.severity === "high");
  const highLongEnough = send.some(
    (i) => i.severity === "high" && now.getTime() - i.since.getTime() >= 60 * 60 * 1000,
  );
  let priority: Priority = quiet ? (highLongEnough ? "high" : "min") : anyHigh ? "high" : "default";
  if (!send.length) priority = "default";

  const n = send.length;
  const title = n
    ? `${n} thing${n === 1 ? "" : "s"} need${n === 1 ? "s" : ""} you (cloud monitor)`
    : "Back to normal (cloud monitor)";
  return { send, newIssues, reminders, resolve, recoveredNotes, title, body: lines.join("\n").trim(), priority };
}

// ------------------------------------------------------------- uptime checks

export interface UptimeCheck {
  id: string;
  ok: boolean;
  status: number | null;
  error: string | null;
}

export async function checkUrl(
  e: ExpectedRow,
  fetcher: typeof fetch = fetch,
  anonKey: string | undefined = undefined,
): Promise<UptimeCheck> {
  const url = String(e.spec.url);
  const wantStatus = Number(e.spec.expect_status ?? 200);
  const marker = e.spec.expect_marker ? String(e.spec.expect_marker) : null;
  const headers: Record<string, string> = { "User-Agent": "lv-ops-monitor/1" };
  if (e.spec.auth === "supabase-anon" && anonKey) headers["apikey"] = anonKey;
  try {
    const res = await fetcher(url, { headers, redirect: "follow", signal: AbortSignal.timeout(10_000) });
    let ok = res.status === wantStatus;
    if (ok && marker) {
      const text = (await res.text()).slice(0, 400_000);
      ok = text.includes(marker);
      return { id: e.id, ok, status: res.status, error: ok ? null : "expected content missing" };
    }
    await res.body?.cancel();
    return { id: e.id, ok, status: res.status, error: null };
  } catch (err) {
    const name = (err as Error).name;
    return { id: e.id, ok: false, status: null, error: name === "TimeoutError" ? "timed out" : name };
  }
}

// ------------------------------------------------- GitHub Actions scheduled runs

interface RunInfo {
  id: number;
  name: string;
  path?: string;
  workflow_id: number;
  status: string;
  conclusion: string | null;
  updated_at: string;
}

/** Latest completed scheduled run per workflow, across the token's repos. */
export async function pollScheduledFailures(
  token: string,
  owner: string,
  fetcher: typeof fetch = fetch,
  now: Date = new Date(),
): Promise<GhaFailure[]> {
  const headers = {
    "Authorization": `Bearer ${token}`,
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "lv-ops-monitor",
  };
  const get = async (path: string) => {
    const res = await fetcher(`https://api.github.com${path}`, { headers, signal: AbortSignal.timeout(15_000) });
    if (!res.ok) {
      await res.body?.cancel();
      throw new Error(`GitHub HTTP ${res.status} for ${path.split("?")[0]}`);
    }
    return await res.json();
  };
  const repos = (await get("/user/repos?per_page=100&sort=pushed")) as {
    full_name: string;
    name: string;
    owner: { login: string };
    archived: boolean;
    pushed_at: string;
  }[];
  const cutoff = now.getTime() - 120 * DAY_MS;
  const failures: GhaFailure[] = [];
  for (const repo of repos) {
    if (repo.owner.login !== owner || repo.archived) continue;
    if (new Date(repo.pushed_at).getTime() < cutoff) continue;
    let data: { workflow_runs?: RunInfo[] };
    try {
      data = await get(`/repos/${repo.full_name}/actions/runs?event=schedule&per_page=30`);
    } catch {
      continue; // Actions disabled or not visible to this token: skip the repo, keep the rest
    }
    const latest = new Map<number, RunInfo>();
    for (const run of data.workflow_runs ?? []) {
      if (run.status !== "completed") continue;
      const seen = latest.get(run.workflow_id);
      if (!seen || run.updated_at > seen.updated_at) latest.set(run.workflow_id, run);
    }
    for (const run of latest.values()) {
      if (["failure", "timed_out", "startup_failure"].includes(run.conclusion ?? "")) {
        failures.push({ repo: repo.name, workflow: run.name, runId: String(run.id), at: run.updated_at });
      }
    }
  }
  return failures;
}
