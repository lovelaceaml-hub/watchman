// Heartbeat v1 validation (docs/HEARTBEAT-SCHEMA.md, config/heartbeat.schema.json).

export const HOSTS = ["mac", "gha", "vm", "firebase", "vercel", "apps-script", "routine", "supabase"] as const;
export const STATUSES = ["start", "ok", "warn", "fail"] as const;
export const MAX_BATCH = 200;
export const MAX_FUTURE_SKEW_MS = 10 * 60 * 1000;

const JOB_RE = /^[a-z0-9][a-z0-9-]{1,63}$/;
const TS_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?(Z|[+-]\d{2}:\d{2})$/;
const KEYS = new Set(["v", "job", "host", "status", "ts", "run_id", "duration_s", "detail", "source"]);

export interface Beat {
  job: string;
  host: string;
  status: string;
  ts: Date;
  run_id: string | null;
  duration_s: number | null;
  detail: string | null;
  source: string;
}

export type Checked = { ok: true; beat: Beat } | { ok: false; reason: string };

/** Plain text on one line, at most 140 characters. */
export function cleanText(text: string, max = 140): string {
  // deno-lint-ignore no-control-regex
  return text.replace(/[\u0000-\u001f\u007f]/g, " ").replace(/\s+/g, " ").trim().slice(0, max);
}

export function checkBeat(raw: unknown, now: Date): Checked {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) {
    return { ok: false, reason: "not an object" };
  }
  const b = raw as Record<string, unknown>;
  for (const key of Object.keys(b)) {
    if (!KEYS.has(key)) return { ok: false, reason: `unexpected key ${key}` };
  }
  if (b.v !== 1) return { ok: false, reason: "v must be 1" };
  if (typeof b.job !== "string" || !JOB_RE.test(b.job)) return { ok: false, reason: "bad job" };
  if (typeof b.host !== "string" || !(HOSTS as readonly string[]).includes(b.host)) {
    return { ok: false, reason: "bad host" };
  }
  if (typeof b.status !== "string" || !(STATUSES as readonly string[]).includes(b.status)) {
    return { ok: false, reason: "bad status" };
  }
  if (typeof b.ts !== "string" || !TS_RE.test(b.ts)) {
    return { ok: false, reason: "ts must be RFC 3339 with Z or an offset" };
  }
  const ts = new Date(b.ts);
  if (Number.isNaN(ts.getTime())) return { ok: false, reason: "bad ts" };
  if (ts.getTime() - now.getTime() > MAX_FUTURE_SKEW_MS) {
    return { ok: false, reason: "ts is more than 10 minutes in the future" };
  }
  let run_id: string | null = null;
  if (b.run_id !== undefined) {
    if (typeof b.run_id !== "string" || b.run_id.length > 64) return { ok: false, reason: "bad run_id" };
    run_id = cleanText(b.run_id, 64);
  }
  let duration_s: number | null = null;
  if (b.duration_s !== undefined) {
    if (typeof b.duration_s !== "number" || !Number.isFinite(b.duration_s) || b.duration_s < 0 ||
      b.duration_s > 604800) {
      return { ok: false, reason: "bad duration_s" };
    }
    duration_s = b.duration_s;
  }
  let detail: string | null = null;
  if (b.detail !== undefined) {
    if (typeof b.detail !== "string" || b.detail.length > 140) return { ok: false, reason: "bad detail" };
    detail = cleanText(b.detail) || null;
  }
  let source = "direct";
  if (b.source !== undefined) {
    if (b.source !== "ledger" && b.source !== "beacon" && b.source !== "direct") {
      return { ok: false, reason: "bad source" };
    }
    source = b.source;
  }
  return { ok: true, beat: { job: b.job, host: b.host, status: b.status, ts, run_id, duration_s, detail, source } };
}

/** One beat or {beats: [...]}, as an array; null when the shape is wrong. */
export function beatsFromBody(body: unknown): unknown[] | null {
  if (typeof body !== "object" || body === null || Array.isArray(body)) return null;
  const obj = body as Record<string, unknown>;
  if ("beats" in obj) {
    if (Object.keys(obj).length !== 1 || !Array.isArray(obj.beats)) return null;
    if (obj.beats.length < 1 || obj.beats.length > MAX_BATCH) return null;
    return obj.beats;
  }
  return [obj];
}
