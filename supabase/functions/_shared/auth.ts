// X-Ops-Token check. Tokens are stored only as SHA-256 hex hashes with
// scopes; the presented token is hashed and compared against every active
// hash in constant time (no early exit, no hash lookup by value).

export type Scope = "beat" | "notify" | "status" | "monitor" | "manifest";

export interface TokenRow {
  name: string;
  token_sha256: string;
  scopes: string[];
  hosts: string[] | null;
}

export interface Caller {
  name: string;
  scopes: string[];
  hosts: string[] | null;
}

export async function sha256Hex(text: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, "0")).join("");
}

/** Constant-time equality for two strings of any length. */
export function timingSafeEqual(a: string, b: string): boolean {
  const ea = new TextEncoder().encode(a);
  const eb = new TextEncoder().encode(b);
  const len = Math.max(ea.length, eb.length);
  let diff = ea.length ^ eb.length;
  for (let i = 0; i < len; i++) diff |= (ea[i] ?? 0) ^ (eb[i] ?? 0);
  return diff === 0;
}

export async function matchToken(presented: string, rows: TokenRow[]): Promise<Caller | null> {
  const hash = await sha256Hex(presented);
  let found: TokenRow | null = null;
  for (const row of rows) {
    // Every row is compared, matched or not, so timing says nothing about which.
    if (timingSafeEqual(hash, row.token_sha256) && found === null) found = row;
  }
  return found ? { name: found.name, scopes: found.scopes, hosts: found.hosts } : null;
}

export type AuthResult = { ok: true; caller: Caller } | { ok: false; status: 401 | 403; error: string };

export async function authorize(
  req: Request,
  scope: Scope,
  loadTokens: () => Promise<TokenRow[]>,
): Promise<AuthResult> {
  const presented = req.headers.get("x-ops-token") ?? "";
  if (presented.length < 16 || presented.length > 256) {
    return { ok: false, status: 401, error: "missing or invalid X-Ops-Token" };
  }
  const caller = await matchToken(presented, await loadTokens());
  if (!caller) return { ok: false, status: 401, error: "missing or invalid X-Ops-Token" };
  if (!caller.scopes.includes(scope)) return { ok: false, status: 403, error: `token lacks scope ${scope}` };
  return { ok: true, caller };
}
