// Direct Postgres connection (SUPABASE_DB_URL is provided to every Edge
// Function). The ops schema is deliberately not exposed through the Data
// API, so the functions talk to Postgres directly.
import postgres from "npm:postgres@3.4.5";
import type { TokenRow } from "./auth.ts";

let client: ReturnType<typeof postgres> | null = null;

export function db() {
  if (client) return client;
  const url = Deno.env.get("SUPABASE_DB_URL");
  if (!url) throw new Error("SUPABASE_DB_URL is not set");
  client = postgres(url, { max: 2, prepare: false, idle_timeout: 20, connect_timeout: 10 });
  return client;
}

let tokenCache: { at: number; rows: TokenRow[] } | null = null;

/** Active token hashes, cached for 60 seconds per warm instance. */
export async function loadTokens(): Promise<TokenRow[]> {
  if (tokenCache && Date.now() - tokenCache.at < 60_000) return tokenCache.rows;
  const rows = await db()<TokenRow[]>`
    select name, token_sha256, scopes, hosts from ops.tokens where revoked_at is null`;
  tokenCache = { at: Date.now(), rows: [...rows] };
  return tokenCache.rows;
}
