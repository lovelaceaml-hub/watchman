// deno test supabase/functions/tests/   (pure logic: no database, no network)
import { assert, assertEquals, assertFalse, assertMatch, assertStringIncludes } from "./assert.ts";
import { authorize, matchToken, sha256Hex, timingSafeEqual, type TokenRow } from "../_shared/auth.ts";
import { beatsFromBody, checkBeat, cleanText } from "../_shared/beat_schema.ts";
import { digestDue, humanize, isQuietHours, pacificParts } from "../_shared/time.ts";
import { pingHealthchecks, sendPush } from "../_shared/ntfy.ts";

const NOW = new Date("2026-10-06T07:00:00Z");
const good = { v: 1, job: "church-data-backup", host: "mac", status: "ok", ts: "2026-10-06T06:34:39Z" };

Deno.test("a good beat passes and keeps its fields", () => {
  const r = checkBeat({ ...good, run_id: "36527443116", duration_s: 412, detail: "6/6 sets green" }, NOW);
  assert(r.ok);
  if (r.ok) {
    assertEquals(r.beat.ts.toISOString(), "2026-10-06T06:34:39.000Z");
    assertEquals(r.beat.detail, "6/6 sets green");
    assertEquals(r.beat.source, "direct");
  }
});

Deno.test("offsets are accepted and normalised", () => {
  const r = checkBeat({ ...good, ts: "2026-10-05T23:34:39-07:00" }, NOW);
  assert(r.ok);
  if (r.ok) assertEquals(r.beat.ts.toISOString(), "2026-10-06T06:34:39.000Z");
});

Deno.test("naive, future and malformed beats are rejected", () => {
  const cases: [Record<string, unknown>, string][] = [
    [{ ...good, ts: "2026-10-05 21:05:31" }, "RFC 3339"],
    [{ ...good, ts: "2026-10-06T07:11:00Z" }, "future"],
    [{ ...good, v: 2 }, "v must be 1"],
    [{ ...good, job: "Bad Job" }, "bad job"],
    [{ ...good, job: "com.anthony.plaud-transcribe" }, "bad job"],
    [{ ...good, host: "laptop" }, "bad host"],
    [{ ...good, status: "scan" }, "bad status"],
    [{ ...good, detail: "x".repeat(141) }, "bad detail"],
    [{ ...good, extra: 1 }, "unexpected key"],
    [{ ...good, duration_s: -1 }, "bad duration_s"],
  ];
  for (const [beat, reason] of cases) {
    const r = checkBeat(beat, NOW);
    assertFalse(r.ok, JSON.stringify(beat));
    if (!r.ok) assertStringIncludes(r.reason, reason);
  }
});

Deno.test("a beat 9 minutes ahead is tolerated (clock skew)", () => {
  assert(checkBeat({ ...good, ts: "2026-10-06T07:09:00Z" }, NOW).ok);
});

Deno.test("detail is cleaned to one plain line", () => {
  assertEquals(cleanText("a\nb\t\u0007c   d"), "a b c d");
});

Deno.test("body shapes: single, batch, and limits", () => {
  assertEquals(beatsFromBody(good)?.length, 1);
  assertEquals(beatsFromBody({ beats: [good, good] })?.length, 2);
  assertEquals(beatsFromBody({ beats: [] }), null);
  assertEquals(beatsFromBody({ beats: Array(201).fill(good) }), null);
  assertEquals(beatsFromBody({ beats: [good], other: 1 }), null);
  assertEquals(beatsFromBody([good]), null);
  assertEquals(beatsFromBody("x"), null);
});

Deno.test("sha256 matches the Python token script's hashing", async () => {
  // python3 -c "import hashlib;print(hashlib.sha256(b'ops-test-token-0001').hexdigest())"
  assertEquals(
    await sha256Hex("ops-test-token-0001"),
    "504a33b98a05518d5101d18256978ec171c7121b72f3271bad13048b63c7bdb6",
  );
  assertMatch(await sha256Hex("x"), /^[0-9a-f]{64}$/);
});

Deno.test("constant-time compare is correct for equal, different and different-length input", () => {
  assert(timingSafeEqual("abc", "abc"));
  assertFalse(timingSafeEqual("abc", "abd"));
  assertFalse(timingSafeEqual("abc", "abcd"));
  assertFalse(timingSafeEqual("", "a"));
});

async function rows(): Promise<TokenRow[]> {
  return [
    { name: "mac", token_sha256: await sha256Hex("mac-token-aaaaaaaaaaaa"), scopes: ["beat"], hosts: ["mac"] },
    {
      name: "routine",
      token_sha256: await sha256Hex("routine-token-bbbbbbbbbb"),
      scopes: ["beat", "notify", "status"],
      hosts: ["routine"],
    },
  ];
}

Deno.test("matchToken finds the right row and nothing for a wrong token", async () => {
  assertEquals((await matchToken("routine-token-bbbbbbbbbb", await rows()))?.name, "routine");
  assertEquals(await matchToken("nope-nope-nope-nope", await rows()), null);
});

Deno.test("authorize: missing, wrong, wrong scope, and right", async () => {
  const req = (token?: string) =>
    new Request("https://x.supabase.co/functions/v1/beat", { headers: token ? { "X-Ops-Token": token } : {} });
  const load = rows;
  assertEquals(await authorize(req(), "beat", load), { ok: false, status: 401, error: "missing or invalid X-Ops-Token" });
  assertEquals((await authorize(req("wrong-token-wrong-token"), "beat", load)).ok, false);
  const scoped = await authorize(req("mac-token-aaaaaaaaaaaa"), "notify", load);
  assertEquals(scoped.ok ? 0 : scoped.status, 403);
  const fine = await authorize(req("mac-token-aaaaaaaaaaaa"), "beat", load);
  assert(fine.ok);
  if (fine.ok) assertEquals(fine.caller.hosts, ["mac"]);
});

Deno.test("Pacific parts across DST and quiet hours", () => {
  // 2026-10-06 05:30Z is 22:30 PDT on Monday Oct 5.
  assertEquals(pacificParts(new Date("2026-10-06T05:30:00Z")), { date: "2026-10-05", weekday: 1, hour: 22, minute: 30 });
  assert(isQuietHours(new Date("2026-10-06T05:30:00Z")));
  assert(isQuietHours(new Date("2026-10-06T13:59:00Z"))); // 06:59 PDT
  assertFalse(isQuietHours(new Date("2026-10-06T14:00:00Z"))); // 07:00 PDT
  // Winter: 2026-12-07 15:00Z is 07:00 PST.
  assertFalse(isQuietHours(new Date("2026-12-07T15:00:00Z")));
  assert(isQuietHours(new Date("2026-12-07T14:59:00Z")));
});

Deno.test("digest is due Sunday from 17:30 Pacific", () => {
  assertFalse(digestDue(new Date("2026-10-12T00:20:00Z"))); // Sun 17:20 PDT
  assert(digestDue(new Date("2026-10-12T00:30:00Z"))); // Sun 17:30 PDT
  assertFalse(digestDue(new Date("2026-10-12T07:00:00Z"))); // Mon 00:00 PDT
});

Deno.test("humanize", () => {
  assertEquals(humanize(30), "30 minutes");
  assertEquals(humanize(420), "7 hours");
  assertEquals(humanize(60 * 72), "3 days");
});

Deno.test("sendPush degrades gracefully without NTFY_TOPIC", async () => {
  Deno.env.delete("NTFY_TOPIC");
  let called = false;
  const r = await sendPush({ title: "t", message: "m", priority: "default" }, () => {
    called = true;
    return Promise.resolve(new Response("ok"));
  });
  assertEquals(r, { sent: false, reason: "NTFY_TOPIC not set" });
  assertFalse(called);
});

Deno.test("sendPush posts to the topic with headers, ASCII title", async () => {
  Deno.env.set("NTFY_TOPIC", "secret-topic");
  let seen: { url: string; init?: RequestInit } | null = null;
  const r = await sendPush(
    { title: "2 things need you •", message: "body", priority: "high", click: "https://claude.ai/x" },
    (url, init) => {
      seen = { url: String(url), init };
      return Promise.resolve(new Response("ok"));
    },
  );
  Deno.env.delete("NTFY_TOPIC");
  assertEquals(r, { sent: true });
  assertEquals(seen!.url, "https://ntfy.sh/secret-topic");
  const headers = seen!.init!.headers as Record<string, string>;
  assertEquals(headers.Priority, "high");
  assertEquals(headers.Title, "2 things need you ?");
  assertEquals(headers.Click, "https://claude.ai/x");
});

Deno.test("healthchecks ping is skipped when unset and adds /fail on failure", async () => {
  Deno.env.delete("HC_PING_MONITOR");
  assertEquals(await pingHealthchecks(false), "not configured");
  Deno.env.set("HC_PING_MONITOR", "https://hc-ping.com/abc");
  const urls: string[] = [];
  const fake = (url: string | URL | Request) => {
    urls.push(String(url));
    return Promise.resolve(new Response("OK"));
  };
  await pingHealthchecks(false, fake);
  await pingHealthchecks(true, fake);
  Deno.env.delete("HC_PING_MONITOR");
  assertEquals(urls, ["https://hc-ping.com/abc", "https://hc-ping.com/abc/fail"]);
});
