import { assert, assertEquals, assertFalse, assertStringIncludes } from "./assert.ts";
import {
  type AlertRow,
  checkUrl,
  evaluate,
  type ExpectedRow,
  type JobStateRow,
  planAlerts,
  pollScheduledFailures,
  silenceLimitMinutes,
  type UptimeRow,
} from "../_shared/evaluate.ts";

const NOW = new Date("2026-10-06T18:00:00Z"); // 11:00 PDT, not quiet hours
const H = 3600_000;
const ago = (hours: number) => new Date(NOW.getTime() - hours * H).toISOString();

function entry(over: Partial<ExpectedRow> & { id: string }): ExpectedRow {
  return {
    job: over.id,
    host: "mac",
    evidence: "heartbeat",
    state: "active",
    severity: "default",
    interval_minutes: null,
    grace_minutes: null,
    max_silence_hours: 30,
    escalate_after_hours: null,
    fail_threshold: 1,
    start_timeout_minutes: null,
    needs_mac: true,
    rotate_by: null,
    activated_at: ago(1000),
    spec: {},
    ...over,
  };
}

function state(over: Partial<JobStateRow> & { job: string }): JobStateRow {
  return {
    host: "mac",
    last_status: "ok",
    last_ts: ago(1),
    last_ok_ts: ago(1),
    last_fail_ts: null,
    last_start_ts: null,
    fail_streak: 0,
    known: true,
    ...over,
  };
}

const MAC = entry({ id: "mac-alive", max_silence_hours: 6, escalate_after_hours: 12, needs_mac: false, severity: "high" });

Deno.test("silence limit: max_silence_hours wins, else interval plus grace", () => {
  assertEquals(silenceLimitMinutes(entry({ id: "a", max_silence_hours: "1.5" as unknown as number })), 90);
  assertEquals(silenceLimitMinutes(entry({ id: "a", max_silence_hours: null, interval_minutes: 30, grace_minutes: 10 })), 40);
  assertEquals(silenceLimitMinutes(entry({ id: "a", max_silence_hours: null })), null);
});

Deno.test("healthy jobs raise nothing", () => {
  const ev = evaluate(NOW, [MAC, entry({ id: "song-ingest", max_silence_hours: 1 })], [
    state({ job: "mac-alive", last_ts: ago(0.1) }),
    state({ job: "song-ingest", last_ts: ago(0.5) }),
  ], []);
  assertEquals(ev.issues, []);
  assertFalse(ev.macQuiet);
});

Deno.test("a quiet Mac is one line, and Mac jobs are suppressed", () => {
  const ev = evaluate(NOW, [MAC, entry({ id: "song-ingest", max_silence_hours: 1 }),
    entry({ id: "church-cloud-backup", host: "gha", needs_mac: false, max_silence_hours: 27 })], [
    state({ job: "mac-alive", last_ts: ago(7) }),
    state({ job: "song-ingest", last_ts: ago(7) }),
    state({ job: "church-cloud-backup", host: "gha", last_ts: ago(30) }),
  ], []);
  assert(ev.macQuiet);
  assertEquals(ev.issues.map((i) => i.kind).sort(), ["mac-quiet", "silent"]);
  assertEquals(ev.issues.find((i) => i.kind === "mac-quiet")!.severity, "default");
  assertEquals(ev.issues.find((i) => i.kind === "silent")!.id, "church-cloud-backup");
});

Deno.test("Mac quiet escalates to high at 12 hours", () => {
  const ev = evaluate(NOW, [MAC], [state({ job: "mac-alive", last_ts: ago(13) })], []);
  assertEquals(ev.issues[0].severity, "high");
});

Deno.test("a job that never reported is silent only after its window from activation", () => {
  const fresh = entry({ id: "morning-brief", host: "routine", needs_mac: false, max_silence_hours: 26, activated_at: ago(2) });
  assertEquals(evaluate(NOW, [fresh], [], []).issues, []);
  const old = { ...fresh, activated_at: ago(30) };
  const ev = evaluate(NOW, [old], [], []);
  assertStringIncludes(ev.issues[0].message, "never reported");
});

Deno.test("fail_threshold: weekly job needs two in a row", () => {
  const weekly = entry({ id: "docs-scout-weekly", max_silence_hours: 200, fail_threshold: 2 });
  const one = evaluate(NOW, [weekly], [state({ job: "docs-scout-weekly", last_status: "fail", fail_streak: 1 })], []);
  assertEquals(one.issues, []);
  const two = evaluate(NOW, [weekly], [state({ job: "docs-scout-weekly", last_status: "fail", fail_streak: 2 })], []);
  assertEquals(two.issues[0].kind, "failing");
  assertStringIncludes(two.issues[0].message, "last 2 runs");
});

Deno.test("warn never pages; it becomes a digest note", () => {
  const ev = evaluate(NOW, [entry({ id: "ai-system-audit", severity: "digest" })],
    [state({ job: "ai-system-audit", last_status: "warn" })], []);
  assertEquals(ev.issues, []);
  assertEquals(ev.digestNotes.length, 1);
});

Deno.test("start without finish after the timeout is stuck", () => {
  const e = entry({ id: "mymemo-online-mission", start_timeout_minutes: 120 });
  const ok = evaluate(NOW, [e], [state({ job: e.id, last_status: "start", last_start_ts: ago(1), last_ts: ago(1) })], []);
  assertEquals(ok.issues, []);
  const stuck = evaluate(NOW, [e], [state({ job: e.id, last_status: "start", last_start_ts: ago(3), last_ts: ago(3) })], []);
  assertEquals(stuck.issues[0].kind, "stuck");
});

Deno.test("paused, retired and planned entries never alert", () => {
  const entries = ["paused", "retired", "planned"].map((s) => entry({ id: `x-${s}`, state: s }));
  assertEquals(evaluate(NOW, entries, [], []).issues, []);
});

Deno.test("same job name on two hosts is judged separately", () => {
  const mac = entry({ id: "docs-scout-daily", max_silence_hours: 30 });
  const gha = entry({ id: "docs-scout-daily-gha", job: "docs-scout-daily", host: "gha", needs_mac: false, max_silence_hours: 30 });
  const ev = evaluate(NOW, [mac, gha], [
    state({ job: "docs-scout-daily", last_ts: ago(2) }),
    state({ job: "docs-scout-daily", host: "gha", last_status: "fail", fail_streak: 1, last_ts: ago(2) }),
  ], []);
  assertEquals(ev.issues.map((i) => i.id), ["docs-scout-daily-gha"]);
});

Deno.test("uptime: two failures alert, high after an hour, retired site that answers is a note", () => {
  const site = entry({ id: "site-lvrooms", host: "supabase", evidence: "uptime", severity: "high", needs_mac: false,
    spec: { url: "https://lvrooms.web.app/" } });
  const retired = entry({ id: "site-old", host: "supabase", evidence: "uptime", severity: "digest", needs_mac: false,
    spec: { url: "https://old.vercel.app/", expect: "down" } });
  const up = (over: Partial<UptimeRow> & { id: string }): UptimeRow => ({
    url: "", fail_streak: 0, down_since: null, last_status_code: 200, last_error: null, ...over,
  });
  assertEquals(evaluate(NOW, [site], [], [up({ id: "site-lvrooms", fail_streak: 1, down_since: ago(0.2) })]).issues, []);
  const early = evaluate(NOW, [site], [], [up({ id: "site-lvrooms", fail_streak: 2, down_since: ago(0.3), last_status_code: 503 })]);
  assertEquals(early.issues[0].severity, "default");
  assertStringIncludes(early.issues[0].message, "HTTP 503");
  const late = evaluate(NOW, [site], [], [up({ id: "site-lvrooms", fail_streak: 7, down_since: ago(1.2) })]);
  assertEquals(late.issues[0].severity, "high");
  const ghost = evaluate(NOW, [retired], [], [up({ id: "site-old", last_status_code: 200 })]);
  assertEquals(ghost.issues, []);
  assertStringIncludes(ghost.digestNotes[0], "still answers");
});

Deno.test("rotation dates: page once at 14 days, digest note at 45", () => {
  const due = (days: number) => entry({ id: "key", evidence: "dated", host: "supabase", needs_mac: false,
    rotate_by: new Date(NOW.getTime() + days * 86400_000).toISOString().slice(0, 10) });
  assertEquals(evaluate(NOW, [due(30)], [], []).digestNotes.length, 1);
  const soon = evaluate(NOW, [due(10)], [], []);
  assertEquals(soon.issues[0].kind, "rotate");
  assertFalse(soon.issues[0].remind);
});

Deno.test("unknown jobs are listed, never paged", () => {
  const ev = evaluate(NOW, [], [state({ job: "surprise", known: false })], []);
  assertEquals(ev.issues, []);
  assertEquals(ev.unknownJobs, ["surprise (mac)"]);
});

// --------------------------------------------------------------- planning

const alert = (over: Partial<AlertRow>): AlertRow => ({
  id: 1, job: "x", kind: "silent", streak_key: "k", severity: "default", message: "m",
  last_sent_at: ago(1), resolved_at: null, recovered_notified: false, delivered: true, ...over,
});

Deno.test("plan: new issue sends; same streak within a day does not; after a day it reminds", () => {
  const ev = evaluate(NOW, [entry({ id: "song-ingest", max_silence_hours: 1 })], [state({ job: "song-ingest", last_ts: ago(3) })], []);
  const issue = ev.issues[0];
  const first = planAlerts(NOW, false, ev.issues, [], []);
  assertEquals(first.newIssues.length, 1);
  assertEquals(first.title, "1 thing needs you (cloud monitor)");
  assertStringIncludes(first.body, "Gone quiet:");
  const open = alert({ job: issue.id, kind: issue.kind, streak_key: issue.streakKey, last_sent_at: ago(2) });
  assertEquals(planAlerts(NOW, false, ev.issues, [open], []).send.length, 0);
  const stale = { ...open, last_sent_at: ago(25) };
  const again = planAlerts(NOW, false, ev.issues, [stale], []);
  assertEquals(again.reminders.length, 1);
  assertStringIncludes(again.body, "(still)");
});

Deno.test("plan: resolved problems get a recovered note, but not in quiet hours", () => {
  const open = alert({ job: "song-ingest" });
  const day = planAlerts(NOW, false, [], [open], []);
  assertEquals(day.resolve.length, 1);
  assertEquals(day.recoveredNotes.length, 1);
  assertStringIncludes(day.body, "Back to normal:");
  const night = planAlerts(NOW, true, [], [open], []);
  assertEquals(night.resolve.length, 1);
  assertEquals(night.recoveredNotes.length, 0);
  const morning = planAlerts(NOW, false, [], [], [{ ...open, resolved_at: ago(5) }]);
  assertEquals(morning.recoveredNotes.length, 1);
});

Deno.test("plan: quiet hours use min priority unless a high item has failed for an hour", () => {
  const ev = (hoursDown: number) => evaluate(NOW, [entry({ id: "site", evidence: "uptime", host: "supabase", severity: "high",
    needs_mac: false, spec: { url: "https://a.web.app/" } })], [], [{ id: "site", url: "", fail_streak: 3,
    down_since: ago(hoursDown), last_status_code: 500, last_error: null }]).issues;
  assertEquals(planAlerts(NOW, true, ev(0.4), [], []).priority, "min");
  assertEquals(planAlerts(NOW, true, ev(2), [], []).priority, "high");
  assertEquals(planAlerts(NOW, false, ev(0.4), [], []).priority, "default");
  assertEquals(planAlerts(NOW, false, ev(2), [], []).priority, "high");
});

Deno.test("plan: digest-severity issues never page", () => {
  const ev = evaluate(NOW, [entry({ id: "waple-to-music", severity: "digest", max_silence_hours: 1.5 })],
    [state({ job: "waple-to-music", last_ts: ago(5) })], []);
  assertEquals(ev.issues.length, 1);
  assertEquals(planAlerts(NOW, false, ev.issues, [], []).send.length, 0);
});

// ------------------------------------------------------------ network helpers

Deno.test("checkUrl: status, marker, anon key and timeout", async () => {
  const site = entry({ id: "s", evidence: "uptime", spec: { url: "https://a.web.app/", expect_marker: "Study Rooms" } });
  const ok = await checkUrl(site, () => Promise.resolve(new Response("<title>LV Zion · Study Rooms</title>")));
  assert(ok.ok);
  const wrong = await checkUrl(site, () => Promise.resolve(new Response("<title>Something else</title>")));
  assertEquals([wrong.ok, wrong.error], [false, "expected content missing"]);
  const paused = await checkUrl(site, () => Promise.resolve(new Response("DEPLOYMENT_PAUSED", { status: 503 })));
  assertEquals([paused.ok, paused.status], [false, 503]);
  let sentKey = "";
  const health = entry({ id: "h", evidence: "uptime", spec: { url: "https://x.supabase.co/auth/v1/health", auth: "supabase-anon" } });
  await checkUrl(health, (_u, init) => {
    sentKey = (init!.headers as Record<string, string>).apikey;
    return Promise.resolve(new Response("{}"));
  }, "anon-key");
  assertEquals(sentKey, "anon-key");
  const dead = await checkUrl(site, () => Promise.reject(Object.assign(new Error("t"), { name: "TimeoutError" })));
  assertEquals([dead.ok, dead.error], [false, "timed out"]);
});

Deno.test("pollScheduledFailures: latest completed scheduled run per workflow", async () => {
  const responses: Record<string, unknown> = {
    "/user/repos": [
      { full_name: "lovelaceaml-hub/a", name: "a", owner: { login: "lovelaceaml-hub" }, archived: false, pushed_at: ago(24) },
      { full_name: "lovelaceaml-hub/old", name: "old", owner: { login: "lovelaceaml-hub" }, archived: true, pushed_at: ago(24) },
      { full_name: "someone/else", name: "else", owner: { login: "someone" }, archived: false, pushed_at: ago(24) },
      { full_name: "lovelaceaml-hub/noactions", name: "noactions", owner: { login: "lovelaceaml-hub" }, archived: false, pushed_at: ago(24) },
    ],
    "/repos/lovelaceaml-hub/a/actions/runs": {
      workflow_runs: [
        { id: 3, name: "Nightly", workflow_id: 1, status: "completed", conclusion: "failure", updated_at: "2026-10-06T10:00:00Z" },
        { id: 2, name: "Nightly", workflow_id: 1, status: "completed", conclusion: "success", updated_at: "2026-10-05T10:00:00Z" },
        { id: 5, name: "Weekly", workflow_id: 2, status: "completed", conclusion: "success", updated_at: "2026-10-06T09:00:00Z" },
        { id: 4, name: "Weekly", workflow_id: 2, status: "completed", conclusion: "failure", updated_at: "2026-09-29T09:00:00Z" },
        { id: 6, name: "Weekly", workflow_id: 2, status: "in_progress", conclusion: null, updated_at: "2026-10-06T11:00:00Z" },
      ],
    },
  };
  const calls: string[] = [];
  const fake = (url: string | URL | Request, init?: RequestInit) => {
    const path = new URL(String(url)).pathname;
    calls.push(path);
    assertEquals((init!.headers as Record<string, string>).Authorization, "Bearer tkn");
    if (!(path in responses)) return Promise.resolve(new Response("{}", { status: 404 }));
    return Promise.resolve(new Response(JSON.stringify(responses[path]), { status: 200 }));
  };
  const failures = await pollScheduledFailures("tkn", "lovelaceaml-hub", fake, NOW);
  assertEquals(failures, [{ repo: "a", workflow: "Nightly", runId: "3", at: "2026-10-06T10:00:00Z" }]);
  assertEquals(calls, ["/user/repos", "/repos/lovelaceaml-hub/a/actions/runs",
    "/repos/lovelaceaml-hub/noactions/actions/runs"]);
});
