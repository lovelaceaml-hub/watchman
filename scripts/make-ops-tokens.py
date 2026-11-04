#!/usr/bin/env python3
"""Make the cloud monitor's X-Ops-Tokens on YOUR machine.

Run it yourself (Anthony or the lead). It never sends anything anywhere.

    python3 scripts/make-ops-tokens.py                 # mac, cloud, routine, monitor
    python3 scripts/make-ops-tokens.py --with-manifest # also the GitHub sync token
    python3 scripts/make-ops-tokens.py --only mac      # rotate one token
    python3 scripts/make-ops-tokens.py --revoke cloud  # SQL to switch one off

What it does:
  * Prints to the terminal ONLY the SQL that stores each token's SHA-256 hash
    in ops.tokens. Hashes are safe to paste anywhere (Supabase SQL editor, or
    hand them to the lead to run).
  * Writes the plaintext tokens, each with the exact place to paste it, to a
    private file (chmod 600) in your home folder, never to the terminal. Paste
    each one where it says, then delete that file.

Scopes and hosts (a token can only report for its own hosts):
  mac       beat                   host mac              -> Mac config/ops.json
  cloud     beat, notify           gha, vm, firebase,    -> GitHub, Firebase, Vercel,
                                   vercel, apps-script      Apps Script, VM secrets
  routine   beat, notify, status   host routine          -> Claude environment ops-routines
  monitor   monitor                -                     -> Supabase Vault (pg_cron uses it)
  manifest  manifest               -                     -> GitHub secret OPS_TOKEN_MANIFEST (optional)
"""
from __future__ import annotations

import argparse
import hashlib
import os
import secrets
import sys
from datetime import datetime
from pathlib import Path

PROJECT_REF = "cvuwdlmlukepwfffpgdu"

TOKENS = {
    "mac": {
        "scopes": ["beat"],
        "hosts": ["mac"],
        "where": (
            "Mac: ~/Projects/watchman/config/ops.json, key \"token\" "
            "(copy config/ops.example.json, then chmod 600)."
        ),
    },
    "cloud": {
        "scopes": ["beat", "notify"],
        "hosts": ["gha", "vm", "firebase", "vercel", "apps-script", "supabase"],
        "where": (
            "Name OPS_TOKEN_CLOUD everywhere a cloud job beats: GitHub repo secrets of each repo "
            "with a scheduled workflow, Firebase Secret Manager for scheduled functions, Vercel "
            "project env for the preaching crons, Apps Script Script Properties, the Signal VM env file."
        ),
    },
    "routine": {
        "scopes": ["beat", "notify", "status"],
        "hosts": ["routine"],
        "where": (
            "claude.ai/code environment ops-routines: API credential for host "
            f"{PROJECT_REF}.supabase.co, header X-Ops-Token (or environment variable OPS_TOKEN "
            "if API credentials are not available on the plan)."
        ),
    },
    "monitor": {
        "scopes": ["monitor"],
        "hosts": None,
        "where": (
            "Supabase Vault only, so pg_cron can call the monitor. Paste the VAULT SQL below into "
            "the Supabase SQL editor yourself; nobody else needs to see it."
        ),
    },
    "manifest": {
        "scopes": ["manifest"],
        "hosts": None,
        "where": (
            "GitHub: repo lovelaceaml-hub/watchman, Settings, Secrets and variables, Actions, "
            "new repository secret OPS_TOKEN_MANIFEST (lets the manifest workflow sync expected.json)."
        ),
    },
}
DEFAULT = ["mac", "cloud", "routine", "monitor"]


def sql_text_array(values: list[str] | None) -> str:
    if values is None:
        return "null"
    return "array[" + ", ".join(f"'{v}'" for v in values) + "]::text[]"


def make(names: list[str]) -> tuple[str, str]:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    rows, private = [], []
    vault_sql = ""
    for name in names:
        spec = TOKENS[name]
        token = f"ops_{name}_" + secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        rows.append(
            f"  ('{name}', '{digest}', {sql_text_array(spec['scopes'])}, "
            f"{sql_text_array(spec['hosts'])}, 'made {stamp}')"
        )
        private.append(f"[{name}]  scopes: {', '.join(spec['scopes'])}\n  paste into: {spec['where']}\n"
                       f"  token: {token}\n")
        if name == "monitor":
            vault_sql = (
                "-- VAULT SQL (contains the monitor token; run it yourself in the SQL editor):\n"
                "select vault.create_secret('" + token + "', 'ops_monitor_token',\n"
                "  'X-Ops-Token for the ops-monitor pg_cron job');\n"
                "-- When rotating instead of creating, use:\n"
                "-- select vault.update_secret((select id from vault.secrets where name = "
                "'ops_monitor_token'), '" + token + "');\n"
            )
    hash_sql = (
        "-- ops.tokens: hashes only. Safe to share; run in the Supabase SQL editor.\n"
        "insert into ops.tokens (name, token_sha256, scopes, hosts, note) values\n"
        + ",\n".join(rows)
        + "\non conflict (name) do update set token_sha256 = excluded.token_sha256,\n"
        "  scopes = excluded.scopes, hosts = excluded.hosts, note = excluded.note,\n"
        "  revoked_at = null;\n"
    )
    private_text = (
        f"Ops tokens made {stamp}. PRIVATE: paste each token where it says, then delete this file.\n"
        "Never paste a token into chat, a commit, a GitHub issue or a log.\n\n"
        + "\n".join(private)
        + ("\n" + vault_sql if vault_sql else "")
    )
    return hash_sql, private_text


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="comma-separated token names to (re)make, e.g. mac or cloud,routine")
    ap.add_argument("--with-manifest", action="store_true", help="also make the GitHub manifest-sync token")
    ap.add_argument("--revoke", help="print SQL that revokes this token name, and exit")
    ap.add_argument("--out", help="where to write the private file (default: home folder)")
    args = ap.parse_args()

    if args.revoke:
        if args.revoke not in TOKENS:
            print(f"unknown token name {args.revoke}; one of {', '.join(TOKENS)}", file=sys.stderr)
            return 2
        print(f"update ops.tokens set revoked_at = now() where name = '{args.revoke}';")
        return 0

    names = list(dict.fromkeys(args.only.split(","))) if args.only else list(DEFAULT)
    if args.with_manifest and "manifest" not in names:
        names.append("manifest")
    unknown = [n for n in names if n not in TOKENS]
    if unknown:
        print(f"unknown token name(s): {', '.join(unknown)}", file=sys.stderr)
        return 2

    hash_sql, private_text = make(names)
    out = Path(args.out).expanduser() if args.out else (
        Path.home() / f"ops-tokens-{datetime.now().strftime('%Y%m%d-%H%M%S')}.txt"
    )
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(private_text)

    print(hash_sql)
    print(f"-- Plaintext tokens and where to paste each one: {out} (chmod 600).")
    for name in names:
        print(f"--   {name}: {TOKENS[name]['where']}")
    if "monitor" in names:
        print("-- The monitor token's Vault SQL is at the end of that file.")
    print(f"-- When everything is pasted: rm {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
