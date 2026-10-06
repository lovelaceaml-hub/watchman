// Phone pushes through ntfy. The topic is the password, so it lives only in
// the Edge secret NTFY_TOPIC (and the Mac's notify.json), never in GitHub or
// a routine. Unset means: log and report "not sent", never fail the caller.

export type Priority = "min" | "low" | "default" | "high";

export interface Push {
  title: string;
  message: string;
  priority: Priority;
  tags?: string;
  click?: string;
}

export interface PushResult {
  sent: boolean;
  reason?: string;
}

export async function sendPush(push: Push, fetcher: typeof fetch = fetch): Promise<PushResult> {
  const topic = Deno.env.get("NTFY_TOPIC");
  if (!topic) {
    console.log("ntfy: NTFY_TOPIC is not set; push not sent");
    return { sent: false, reason: "NTFY_TOPIC not set" };
  }
  const server = (Deno.env.get("NTFY_SERVER") ?? "https://ntfy.sh").replace(/\/+$/, "");
  const headers: Record<string, string> = {
    // ntfy reads headers as latin-1; keep titles ASCII.
    "Title": push.title.replace(/[^\x20-\x7e]/g, "?"),
    "Priority": push.priority,
    "Tags": push.tags ?? "eyes",
  };
  if (push.click) headers["Click"] = push.click;
  try {
    const res = await fetcher(`${server}/${encodeURIComponent(topic)}`, {
      method: "POST",
      headers,
      body: push.message,
      signal: AbortSignal.timeout(15_000),
    });
    await res.body?.cancel();
    return res.ok ? { sent: true } : { sent: false, reason: `ntfy HTTP ${res.status}` };
  } catch (err) {
    return { sent: false, reason: `ntfy error ${(err as Error).name}` };
  }
}

/** Ping healthchecks.io (HC_PING_MONITOR); "/fail" when the run broke. */
export async function pingHealthchecks(failed: boolean, fetcher: typeof fetch = fetch): Promise<string> {
  const url = Deno.env.get("HC_PING_MONITOR");
  if (!url || !url.startsWith("https://")) return "not configured";
  try {
    const res = await fetcher(failed ? `${url.replace(/\/+$/, "")}/fail` : url, {
      signal: AbortSignal.timeout(10_000),
    });
    await res.body?.cancel();
    return `HTTP ${res.status}`;
  } catch (err) {
    return `error ${(err as Error).name}`;
  }
}
