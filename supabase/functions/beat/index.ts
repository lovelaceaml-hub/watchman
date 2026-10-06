// beat: accepts heartbeats (one object or {"beats": [...]}, at most 200).
// Header X-Ops-Token with scope "beat". Tokens bound to hosts (the Mac token
// to "mac") cannot claim another host. Unknown jobs are stored and listed in
// the digest, never paged. detail is kept only for manifest entries that say
// detail: "allow".
//
// POST .../beat/expected with a token of scope "manifest" replaces
// ops.expected with the manifest (watchman/config/expected.json). Mac-only
// fields (path, notes) are dropped before they reach the cloud.
import { authorize, type Caller } from "../_shared/auth.ts";
import { type Beat, beatsFromBody, checkBeat } from "../_shared/beat_schema.ts";
import { db, loadTokens } from "../_shared/db.ts";
import { json, readJson } from "../_shared/http.ts";

const ID_RE = /^[a-z0-9][a-z0-9-]{1,63}$/;
const MAC_ONLY_FIELDS = ["path", "notes"];

Deno.serve(async (req) => {
  if (req.method !== "POST") return json({ error: "POST only" }, 405);
  const isManifest = new URL(req.url).pathname.replace(/\/+$/, "").endsWith("/expected");
  let auth;
  try {
    auth = await authorize(req, isManifest ? "manifest" : "beat", loadTokens);
  } catch (err) {
    console.error("beat: token lookup failed", (err as Error).message);
    return json({ error: "unavailable" }, 503);
  }
  if (!auth.ok) return json({ error: auth.error }, auth.status);
  const body = await readJson(req, isManifest ? 512 * 1024 : 256 * 1024);
  if (body === null) return json({ error: "body must be JSON (max 256 KB)" }, 400);
  return isManifest ? await syncManifest(body) : await recordBeats(body, auth.caller);
});

async function recordBeats(body: unknown, caller: Caller): Promise<Response> {
  const items = beatsFromBody(body);
  if (!items) return json({ error: "send one beat object or {\"beats\": [...]} with 1 to 200 items" }, 400);
  const now = new Date();
  const rejected: { index: number; reason: string }[] = [];
  const good: Beat[] = [];
  for (const [index, raw] of items.entries()) {
    const checked = checkBeat(raw, now);
    if (!checked.ok) {
      rejected.push({ index, reason: checked.reason });
    } else if (caller.hosts && !caller.hosts.includes(checked.beat.host)) {
      rejected.push({ index, reason: `this token may not report for host ${checked.beat.host}` });
    } else {
      good.push(checked.beat);
    }
  }
  if (!good.length) return json({ accepted: 0, rejected }, 400);
  // Oldest first, so streaks build in the order things happened.
  good.sort((a, b) => a.ts.getTime() - b.ts.getTime());
  const unknown = new Set<string>();
  await db().begin(async (tx) => {
    for (const b of good) {
      const [{ known }] = await tx<{ known: boolean }[]>`
        select ops.record_beat(${b.job}, ${b.host}, ${b.status}, ${b.ts}, ${b.run_id},
                               ${b.duration_s}, ${b.detail}, ${b.source}, ${caller.name}) as known`;
      if (!known) unknown.add(`${b.job} (${b.host})`);
    }
  });
  return json({ accepted: good.length, unknown: [...unknown], rejected });
}

async function syncManifest(body: unknown): Promise<Response> {
  const jobs = Array.isArray(body) ? body : (body as { jobs?: unknown })?.jobs;
  if (!Array.isArray(jobs) || jobs.length === 0) return json({ error: "expected {jobs: [...]}" }, 400);
  const cleaned: Record<string, unknown>[] = [];
  for (const [index, raw] of jobs.entries()) {
    const e = raw as Record<string, unknown>;
    if (typeof e !== "object" || e === null) return json({ error: `jobs[${index}] is not an object` }, 400);
    for (const key of ["id", "host", "evidence", "state", "severity"]) {
      if (typeof e[key] !== "string") return json({ error: `jobs[${index}] is missing ${key}` }, 400);
    }
    if (!ID_RE.test(e.id as string)) return json({ error: `jobs[${index}] has a bad id` }, 400);
    const copy = { ...e };
    for (const key of MAC_ONLY_FIELDS) delete copy[key];
    cleaned.push(copy);
  }
  const sql = db();
  const [{ count }] = await sql<{ count: number }[]>`select ops.sync_expected(${sql.json(cleaned as never)}) as count`;
  return json({ synced: count });
}
