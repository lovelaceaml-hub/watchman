#!/usr/bin/env python3
"""Print the SQL that loads config/expected.json into ops.expected.

    python3 scripts/manifest-sync-sql.py > /tmp/sync.sql

It validates the manifest first (exit 1 on any error) and drops Mac-only
fields (path, notes) so local file paths never reach the cloud. The same
thing happens through POST .../functions/v1/beat/expected (scope manifest)
from the GitHub workflow once OPS_TOKEN_MANIFEST exists.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import manifest as mf  # noqa: E402

MAC_ONLY_FIELDS = ("path", "notes")


def cloud_jobs(manifest: dict) -> list[dict]:
    return [{k: v for k, v in e.items() if k not in MAC_ONLY_FIELDS} for e in manifest["jobs"]]


def main() -> int:
    manifest = mf.load_manifest()
    errors = mf.validate(manifest)
    if errors:
        for e in errors:
            print(e, file=sys.stderr)
        return 1
    payload = json.dumps(cloud_jobs(manifest), separators=(",", ":"))
    if "$manifest$" in payload:
        print("manifest contains the dollar-quote tag; refusing", file=sys.stderr)
        return 1
    print(f"select ops.sync_expected($manifest${payload}$manifest$::jsonb) as synced;")
    return 0


if __name__ == "__main__":
    sys.exit(main())
