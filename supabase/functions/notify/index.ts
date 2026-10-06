// notify: a relay so routines and cloud jobs can reach Anthony's phone
// without ever holding the ntfy topic. Scope "notify". Body:
//   {"event": "weekly-report", "title": "...", "message": "...", "url": "https://..."}
// Titles and messages must be generic (project, section, status): this
// function cleans and caps them, rate-limits each token to 20 sends an hour,
// and lowers the priority to "min" during quiet hours (22:00 to 07:00 PT)
// unless the event is "failure".
import { authorize } from "../_shared/auth.ts";
import { cleanText } from "../_shared/beat_schema.ts";
import { db, loadTokens } from "../_shared/db.ts";
import { json, readJson } from "../_shared/http.ts";
import { type Priority, sendPush } from "../_shared/ntfy.ts";
import { isQuietHours } from "../_shared/time.ts";

const EVENT_RE = /^[a-z0-9][a-z0-9-]{1,40}$/;
const CLICK_RE = /^https:\/\/(claude\.ai|github\.com|[a-z0-9-]+\.supabase\.co|[a-z0-9-]+\.vercel\.app|[a-z0-9-]+\.web\.app)\//;
const PER_HOUR = 20;

Deno.serve(async (req) => {
  if (req.method !== "POST") return json({ error: "POST only" }, 405);
  let auth;
  try {
    auth = await authorize(req, "notify", loadTokens);
  } catch (err) {
    console.error("notify: token lookup failed", (err as Error).message);
    return json({ error: "unavailable" }, 503);
  }
  if (!auth.ok) return json({ error: auth.error }, auth.status);

  const body = (await readJson(req, 16 * 1024)) as Record<string, unknown> | null;
  if (!body || typeof body !== "object") return json({ error: "body must be a JSON object" }, 400);
  const event = typeof body.event === "string" && EVENT_RE.test(body.event) ? body.event : null;
  const title = typeof body.title === "string" ? cleanText(body.title, 80) : "";
  const message = typeof body.message === "string" ? cleanText(body.message, 300) : "";
  if (!event || !title || !message) return json({ error: "event, title and message are required" }, 400);
  const click = typeof body.url === "string" && body.url.length <= 300 && CLICK_RE.test(body.url)
    ? body.url
    : undefined;

  const sql = db();
  const [{ recent }] = await sql<{ recent: number }[]>`
    select count(*)::int as recent from ops.notify_log
     where token_name = ${auth.caller.name} and sent_at > now() - interval '1 hour'`;
  if (recent >= PER_HOUR) return json({ sent: false, reason: "rate limited (20 an hour)" }, 429);

  const failure = event === "failure";
  const priority: Priority = isQuietHours(new Date()) && !failure ? "min" : failure ? "high" : "default";
  const result = await sendPush({ title, message, priority, tags: failure ? "warning" : "bell", click });
  await sql`insert into ops.notify_log (token_name, event, delivered)
            values (${auth.caller.name}, ${event}, ${result.sent})`;
  return json(result, result.sent ? 200 : 202);
});
