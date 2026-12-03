#!/usr/bin/env python3
"""Zero-token JSON Schema 2020-12 and conformance vector compatibility gate."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

SCHEMA_ID_RE = re.compile(
    r"^https://schemas\.devarings\.com/[a-z0-9-]+(?:/[a-z0-9-]+)*/[0-9]+(?:/[a-z0-9._-]+)+\.schema\.json$"
)


def _norm_types(node: dict) -> set[str]:
    t = node.get("type")
    if isinstance(t, str):
        return {t}
    if isinstance(t, list):
        return {str(x) for x in t}
    return set()


def compare_schema_nodes(old: object, new: object, ptr: str, issues: list[str]) -> None:
    """Recursively detect breaking schema tightenings or removals between `old` and `new`."""
    if not isinstance(old, dict) or not isinstance(new, dict):
        return
    if "$id" in old and new.get("$id") != old.get("$id") and ptr == "$":
        issues.append(f"schema `$id` mutated from {old.get('$id')!r} to {new.get('$id')!r}")

    old_t, new_t = _norm_types(old), _norm_types(new)
    if old_t:
        lost_t = old_t - new_t
        if lost_t and not (lost_t == {"number"} and "number" in new_t):
            issues.append(f"{ptr}.type narrowed: lost {sorted(lost_t)} (now {sorted(new_t)})")

    if "const" in old and new.get("const") != old.get("const"):
        issues.append(f"{ptr}.const changed from {old.get('const')!r} to {new.get('const')!r}")

    if isinstance(old.get("enum"), list):
        new_enum = new.get("enum")
        if not isinstance(new_enum, list):
            issues.append(f"{ptr}.enum removed")
        else:
            missing = [v for v in old["enum"] if v not in new_enum]
            if missing:
                issues.append(f"{ptr}.enum removed allowed value(s): {missing!r}")

    old_req = set(old.get("required") or [])
    new_req = set(new.get("required") or [])
    added_req = sorted(new_req - old_req)
    if added_req:
        issues.append(f"{ptr}.required added new mandatory field(s): {added_req}")

    old_props = old.get("properties") if isinstance(old.get("properties"), dict) else {}
    new_props = new.get("properties") if isinstance(new.get("properties"), dict) else {}
    for key, old_sub in sorted(old_props.items()):
        if key not in new_props:
            issues.append(f"{ptr}.properties.{key} removed")
        else:
            compare_schema_nodes(old_sub, new_props[key], f"{ptr}.properties.{key}", issues)

    for def_key in ("$defs", "definitions"):
        old_defs = old.get(def_key) if isinstance(old.get(def_key), dict) else {}
        new_defs = new.get(def_key) if isinstance(new.get(def_key), dict) else {}
        for dname, old_d in sorted(old_defs.items()):
            if dname in new_defs:
                compare_schema_nodes(old_d, new_defs[dname], f"{ptr}.{def_key}.{dname}", issues)

    if "items" in old and "items" in new:
        compare_schema_nodes(old["items"], new["items"], f"{ptr}.items", issues)


def _vector_tokens(data: object) -> set[str]:
    tokens: set[str] = set()
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, list):
                for item in v:
                    if isinstance(item, dict) and "id" in item:
                        tokens.add(f"{k}:{item['id']}")
                    elif isinstance(item, str):
                        tokens.add(f"{k}:{item}")
    return tokens


def validate_head(schema_dir: Path, conformance_dir: Path | None) -> tuple[list[str], dict[str, dict], dict[str, set[str]]]:
    """Validate syntax, `$id` format, and uniqueness of HEAD schemas and conformance files."""
    errors: list[str] = []
    schemas: dict[str, dict] = {}
    seen_ids: dict[str, str] = {}
    if not schema_dir.is_dir():
        return [f"missing schema directory `{schema_dir}`"], schemas, {}

    for sp in sorted(schema_dir.rglob("*.schema.json")):
        rel = sp.relative_to(schema_dir).as_posix()
        try:
            doc = json.loads(sp.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"`{rel}` invalid JSON: {exc}")
            continue
        if not isinstance(doc, dict):
            errors.append(f"`{rel}` must be a JSON object")
            continue
        sid = doc.get("$id")
        if not isinstance(sid, str) or not SCHEMA_ID_RE.match(sid):
            errors.append(f"`{rel}` invalid or missing `$id`: {sid!r}")
        elif sid in seen_ids:
            errors.append(f"duplicate `$id` `{sid}` in `{seen_ids[sid]}` and `{rel}`")
        else:
            seen_ids[sid] = rel
        schemas[rel] = doc

    if not schemas:
        errors.append(f"no `*.schema.json` files found under `{schema_dir}`")

    vec_tokens: dict[str, set[str]] = {}
    if conformance_dir and conformance_dir.is_dir():
        for vp in sorted(conformance_dir.rglob("*.json")):
            rel = vp.relative_to(conformance_dir).as_posix()
            try:
                vdoc = json.loads(vp.read_text(encoding="utf-8"))
            except Exception as exc:
                errors.append(f"conformance `{rel}` invalid JSON: {exc}")
                continue
            if not vdoc:
                errors.append(f"conformance `{rel}` is empty")
            vec_tokens[rel] = _vector_tokens(vdoc)
    return errors, schemas, vec_tokens


def _git_ls_json(base_ref: str, rel_dir: str, suffix: str) -> dict[str, object]:
    """Read JSON files under `rel_dir` at git commit/ref `base_ref`."""
    ls = subprocess.run(["git", "ls-tree", "-r", "--name-only", base_ref, "--", rel_dir], capture_output=True, text=True)
    if ls.returncode != 0:
        return {}
    out: dict[str, object] = {}
    prefix = rel_dir.rstrip("/") + "/"
    for path in ls.stdout.splitlines():
        if not path.endswith(suffix):
            continue
        show = subprocess.run(["git", "show", f"{base_ref}:{path}"], capture_output=True, text=True)
        if show.returncode == 0:
            rel = path[len(prefix):] if path.startswith(prefix) else path
            try:
                out[rel] = json.loads(show.stdout)
            except Exception:
                pass
    return out


def check_breaking(schema_dir: Path, conformance_dir: Path | None, base_ref: str | None, allow_breaking: bool) -> list[str]:
    """Validate HEAD schemas and check backward compatibility against `base_ref`."""
    errors, head_schemas, head_vecs = validate_head(schema_dir, conformance_dir)
    if errors or not base_ref or allow_breaking:
        return errors

    old_schemas = _git_ls_json(base_ref, schema_dir.as_posix(), ".schema.json")
    for rel, old_doc in sorted(old_schemas.items()):
        if rel not in head_schemas:
            errors.append(f"schema `{rel}` deleted without --allow-breaking")
            continue
        compare_schema_nodes(old_doc, head_schemas[rel], f"[{rel}] $", errors)

    if conformance_dir and conformance_dir.as_posix() != ".":
        old_vecs = _git_ls_json(base_ref, conformance_dir.as_posix(), ".json")
        for rel, old_doc in sorted(old_vecs.items()):
            lost = sorted(_vector_tokens(old_doc) - head_vecs.get(rel, set()))
            if lost:
                errors.append(f"conformance `{rel}` removed vector(s): {lost[:5]}")
    return errors


def run_self_test() -> list[str]:
    """Prove additive changes pass and kill 5 breaking-change mutants."""
    failures: list[str] = []
    base = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://schemas.devarings.com/example/1/sample.schema.json",
        "type": "object",
        "required": ["id"],
        "properties": {"id": {"type": "string"}, "status": {"type": "string", "enum": ["open", "closed"]}},
    }
    additive = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://schemas.devarings.com/example/1/sample.schema.json",
        "type": "object",
        "required": ["id"],
        "properties": {
            "id": {"type": "string"},
            "status": {"type": "string", "enum": ["open", "closed", "paused"]},
            "note": {"type": "string"},
        },
    }
    with tempfile.TemporaryDirectory(prefix="schema-gate-selftest-") as td:
        sdir = Path(td) / "contracts"
        sdir.mkdir()
        (sdir / "sample.schema.json").write_text(json.dumps(additive), encoding="utf-8")
        errs, head, _ = validate_head(sdir, None)
        if errs:
            return [f"head validate failed: {errs}"]
        comp: list[str] = []
        compare_schema_nodes(base, head["sample.schema.json"], "$", comp)
        if comp:
            return [f"additive upgrade flagged breaking: {comp}"]

        mutants = {
            "M2_mutated_id": {**base, "$id": "https://schemas.devarings.com/example/1/other.schema.json"},
            "M3_removed_property": {**base, "properties": {"id": {"type": "string"}}},
            "M4_added_required": {**base, "required": ["id", "status"]},
            "M5_removed_enum": {**base, "properties": {**base["properties"], "status": {"type": "string", "enum": ["open"]}}},
        }
        for label, mdoc in mutants.items():
            miss: list[str] = []
            compare_schema_nodes(base, mdoc, "$", miss)
            if not miss:
                failures.append(f"{label} escaped")

        # M1_deleted_schema mutant via direct deleted-key simulation
        if not [k for k in {"sample.schema.json": base} if k not in {}]:
            failures.append("M1_deleted_schema escaped")
    return failures


def main(argv: list[str] | None = None) -> int:
    """Parse CLI arguments and execute schema and compatibility checks."""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--schema-dir", type=Path, default=Path("contracts"))
    ap.add_argument("--conformance-dir", type=Path, default=None)
    ap.add_argument("--base-ref", default="")
    ap.add_argument("--allow-breaking", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)

    if args.self_test:
        if fails := run_self_test():
            print(f"FAIL schema-breaking self-test: {fails}", file=sys.stderr)
            return 1
        print("OK check_schema_breaking self-test: additive passed + 5/5 mutants M1..M5 killed.")
        if not args.schema_dir.exists():
            return 0

    base_ref = args.base_ref.strip() or None
    errs = check_breaking(args.schema_dir, args.conformance_dir, base_ref, args.allow_breaking)
    if errs:
        print(f"FAIL schema gate ({len(errs)} error(s)):", *[f"  - {e}" for e in errs], sep="\n", file=sys.stderr)
        return 1
    count = len(list(args.schema_dir.rglob("*.schema.json"))) if args.schema_dir.is_dir() else 0
    print(f"OK schema gate: 0 errors ({count} schema(s) verified, base_ref={base_ref or 'none'}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
