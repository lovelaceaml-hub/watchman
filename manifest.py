"""The expected-schedule manifest (config/expected.json) and its checks.

One file says what should report, from where and how often. watchman.py reads
it on the Mac; the cloud monitor reads the same entries from ops.expected.
Python stdlib only (the Mac runs /usr/bin/python3), so this module carries a
small JSON Schema checker that covers exactly the keywords the schema uses.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MANIFEST_FILE = ROOT / "config" / "expected.json"
SCHEMA_FILE = ROOT / "config" / "expected.schema.json"
HEARTBEAT_SCHEMA_FILE = ROOT / "config" / "heartbeat.schema.json"

ALERTING_STATES = ("active",)
QUIET_STATES = ("paused", "retired")


# ------------------------------------------------------------ schema checker

_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "null": type(None),
}


def _type_ok(value, name: str) -> bool:
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, _TYPES[name])


def _resolve(root: dict, ref: str) -> dict:
    if not ref.startswith("#/"):
        raise ValueError(f"only local refs are supported: {ref}")
    node = root
    for part in ref[2:].split("/"):
        node = node[part]
    return node


def schema_errors(value, schema: dict, root: dict | None = None, where: str = "$") -> list[str]:
    """Every way `value` breaks `schema` (a subset of JSON Schema 2020-12)."""
    root = root if root is not None else schema
    errors: list[str] = []
    if "$ref" in schema:
        errors += schema_errors(value, _resolve(root, schema["$ref"]), root, where)
    if "type" in schema:
        names = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_type_ok(value, n) for n in names):
            return errors + [f"{where}: expected {'/'.join(names)}"]
    if "const" in schema and value != schema["const"]:
        errors.append(f"{where}: must be {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{where}: {value!r} is not one of {schema['enum']}")
    if isinstance(value, str):
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append(f"{where}: {value!r} does not match {schema['pattern']}")
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{where}: shorter than {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{where}: longer than {schema['maxLength']}")
    if _type_ok(value, "number"):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{where}: below {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{where}: above {schema['maximum']}")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            errors.append(f"{where}: must be above {schema['exclusiveMinimum']}")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{where}: fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{where}: more than {schema['maxItems']} items")
        if "items" in schema:
            for i, item in enumerate(value):
                errors += schema_errors(item, schema["items"], root, f"{where}[{i}]")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{where}: missing {key}")
        props = schema.get("properties", {})
        for key, item in value.items():
            if key in props:
                errors += schema_errors(item, props[key], root, f"{where}.{key}")
            elif schema.get("additionalProperties") is False:
                errors.append(f"{where}: unexpected key {key}")
    for sub in schema.get("allOf", []):
        errors += schema_errors(value, sub, root, where)
    if "anyOf" in schema and not any(
        not schema_errors(value, sub, root, where) for sub in schema["anyOf"]
    ):
        errors.append(f"{where}: matches none of the allowed shapes")
    if "oneOf" in schema:
        matches = sum(1 for sub in schema["oneOf"] if not schema_errors(value, sub, root, where))
        if matches != 1:
            errors.append(f"{where}: must match exactly one allowed shape (matched {matches})")
    if "if" in schema and not schema_errors(value, schema["if"], root, where):
        errors += schema_errors(value, schema.get("then", {}), root, where)
    return errors


# ----------------------------------------------------------------- manifest


def load_manifest(path: Path = MANIFEST_FILE) -> dict:
    return json.loads(Path(path).read_text())


def beat_job(entry: dict) -> str:
    """The job name a beat for this entry carries (defaults to the id)."""
    return entry.get("job") or entry["id"]


def ledger_job(entry: dict) -> str:
    """The job name this entry writes into the Mac ledger."""
    return entry.get("ledger_job") or beat_job(entry)


def semantic_errors(manifest: dict) -> list[str]:
    """Rules a JSON Schema cannot say: uniqueness across entries."""
    errors: list[str] = []
    seen_ids: set[str] = set()
    seen_beats: dict[tuple[str, str], str] = {}
    seen_ledger: dict[str, str] = {}
    seen_labels: dict[str, str] = {}
    for entry in manifest.get("jobs", []):
        jid = entry.get("id", "?")
        if jid in seen_ids:
            errors.append(f"duplicate id {jid}")
        seen_ids.add(jid)
        key = (beat_job(entry), entry.get("host", ""))
        if key in seen_beats:
            errors.append(f"{jid}: job {key[0]} on host {key[1]} is also used by {seen_beats[key]}")
        seen_beats[key] = jid
        if entry.get("host") == "mac" and entry.get("evidence") in ("heartbeat", "none"):
            name = ledger_job(entry)
            if name in seen_ledger:
                errors.append(f"{jid}: ledger job {name} is also used by {seen_ledger[name]}")
            seen_ledger[name] = jid
        label = entry.get("label")
        if label:
            if label in seen_labels:
                errors.append(f"{jid}: label {label} is also used by {seen_labels[label]}")
            seen_labels[label] = jid
    return errors


def validate(manifest: dict, schema: dict | None = None) -> list[str]:
    schema = schema if schema is not None else json.loads(SCHEMA_FILE.read_text())
    return schema_errors(manifest, schema) + semantic_errors(manifest)


def silence_limit_hours(entry: dict) -> float | None:
    """How long this entry may go without evidence before it is 'gone quiet'."""
    if entry.get("max_silence_hours") is not None:
        return float(entry["max_silence_hours"])
    if entry.get("interval_minutes") is not None:
        return (entry["interval_minutes"] + entry.get("grace_minutes", 0)) / 60.0
    return None


def mac_ledger_index(manifest: dict) -> dict[str, dict]:
    """Ledger job name -> manifest entry, for Mac heartbeat entries."""
    index: dict[str, dict] = {}
    for entry in manifest.get("jobs", []):
        if entry.get("host") != "mac":
            continue
        if entry.get("evidence") not in ("heartbeat", "none"):
            continue
        index[ledger_job(entry)] = entry
    return index


def mac_entries(manifest: dict, evidence: str | None = None) -> list[dict]:
    return [
        e for e in manifest.get("jobs", [])
        if e.get("host") == "mac" and (evidence is None or e.get("evidence") == evidence)
    ]


def fleet_entries(manifest: dict) -> list[dict]:
    """Entries that appear in fleet-status.json (the old fleet-health labels)."""
    out = []
    for e in manifest.get("jobs", []):
        if e.get("host") != "mac" or not e.get("label"):
            continue
        include = e.get("fleet")
        if include is None:
            include = e.get("state") != "retired"
        if include:
            out.append(e)
    return out
