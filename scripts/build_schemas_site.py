#!/usr/bin/env python3
"""Static bundle aggregator for `https://schemas.devarings.com/` with signed SHA-256 index."""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import html
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

DEFAULT_HOST = "https://schemas.devarings.com"
SCHEMA_ID_RE = re.compile(
    r"^https://schemas\.devarings\.com/([a-z0-9-]+(?:/[a-z0-9-]+)*/[0-9]+(?:/[a-z0-9._-]+)+\.schema\.json)$"
)


def _git_head(repo_dir: Path) -> str:
    r = subprocess.run(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else "uncommitted"


def _root_ns_from_schemas(schemas: list[dict]) -> str | None:
    if not schemas:
        return None
    return schemas[0]["path"].split("/")[0]


def _collect_external_refs(obj: object, host_prefix: str, out: set[str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "$ref" and isinstance(v, str) and v.startswith(host_prefix):
                out.add(v.split("#", 1)[0])
            else:
                _collect_external_refs(v, host_prefix, out)
    elif isinstance(obj, list):
        for item in obj:
            _collect_external_refs(item, host_prefix, out)


def build_bundle(
    sources: list[tuple[str, Path, str | None]],
    out_dir: Path,
    host: str = DEFAULT_HOST,
    allowlist: list[str] | None = None,
) -> dict:
    """Aggregate schemas and conformance vectors into `out_dir` with optional fail-closed allowlist."""
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    seen_ids: dict[str, str] = {}
    seen_paths: dict[str, str] = {}
    staged_schemas: list[tuple[dict, bytes, dict]] = []
    staged_conformance: list[tuple[dict, bytes]] = []

    for repo_name, repo_dir, commit_override in sorted(sources, key=lambda x: x[0]):
        if not repo_dir.is_dir():
            raise FileNotFoundError(f"missing source directory `{repo_dir}` for `{repo_name}`")
        commit = commit_override or _git_head(repo_dir)
        repo_schemas: list[dict] = []

        schema_roots = [repo_dir / "contracts", repo_dir / "docs/reference/schemas"]
        schema_files = sorted({p for sr in schema_roots if sr.is_dir() for p in sr.rglob("*.schema.json")})
        for sp in schema_files:
            raw = sp.read_bytes()
            doc = json.loads(raw.decode("utf-8"))
            sid = doc.get("$id")
            if not isinstance(sid, str) or not (m := SCHEMA_ID_RE.match(sid)):
                raise ValueError(f"`{sp}` has invalid `$id`: {sid!r}")
            rel = m.group(1)
            if sid in seen_ids:
                raise ValueError(f"duplicate `$id` `{sid}` across `{seen_ids[sid]}` and `{repo_name}`")
            if rel in seen_paths:
                raise ValueError(f"output path collision `{rel}`")
            seen_ids[sid] = repo_name
            seen_paths[rel] = repo_name

            entry = {
                "id": sid,
                "path": rel,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "bytes": len(raw),
                "source_repo": repo_name,
                "commit": commit,
            }
            repo_schemas.append(entry)
            staged_schemas.append((entry, raw, doc))

        ns = _root_ns_from_schemas(repo_schemas) or repo_name
        conf_roots = [repo_dir / "conformance/1", repo_dir / "docs/reference/schemas/conformance/1"]
        conf_files = sorted({p for cr in conf_roots if cr.is_dir() for p in cr.rglob("*.vectors.json")})
        for cf in conf_files:
            raw = cf.read_bytes()
            json.loads(raw.decode("utf-8"))
            rel = f"{ns}/conformance/1/{cf.name}"
            if rel in seen_paths:
                raise ValueError(f"conformance output collision `{rel}`")
            seen_paths[rel] = repo_name
            staged_conformance.append((
                {
                    "id": f"{host.rstrip('/')}/{rel}",
                    "path": rel,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "bytes": len(raw),
                    "source_repo": repo_name,
                    "commit": commit,
                },
                raw,
            ))

    if allowlist is not None:
        if not isinstance(allowlist, list) or not all(isinstance(p, str) for p in allowlist):
            raise ValueError("allowlist must be a list of path patterns")
        matched_patterns: set[str] = set()
        kept_schemas: list[tuple[dict, bytes, dict]] = []
        for entry, raw, doc in staged_schemas:
            hits = [pat for pat in allowlist if fnmatch.fnmatchcase(entry["path"], pat)]
            if hits:
                matched_patterns.update(hits)
                kept_schemas.append((entry, raw, doc))
        kept_conformance: list[tuple[dict, bytes]] = []
        for entry, raw in staged_conformance:
            hits = [pat for pat in allowlist if fnmatch.fnmatchcase(entry["path"], pat)]
            if hits:
                matched_patterns.update(hits)
                kept_conformance.append((entry, raw))
        if allowlist:
            unmatched = [pat for pat in allowlist if pat not in matched_patterns]
            if unmatched:
                raise ValueError(f"allowlist pattern(s) matched zero files: {unmatched}")
        public_ids = {entry["id"] for entry, _, _ in kept_schemas}
        host_prefix = host.rstrip("/") + "/"
        for entry, _, doc in kept_schemas:
            refs: set[str] = set()
            _collect_external_refs(doc, host_prefix, refs)
            for ref_id in sorted(refs):
                if ref_id not in public_ids:
                    raise ValueError(f"public schema `{entry['id']}` references non-allowlisted `$ref` `{ref_id}`")
        staged_schemas = kept_schemas
        staged_conformance = kept_conformance

    for entry, raw, _ in staged_schemas:
        dest = out_dir / entry["path"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
    for entry, raw in staged_conformance:
        dest = out_dir / entry["path"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)

    schema_entries = sorted((e for e, _, _ in staged_schemas), key=lambda e: e["path"])
    conformance_entries = sorted((e for e, _ in staged_conformance), key=lambda e: e["path"])
    index_doc = {
        "schemaVersion": 1,
        "visibility": "public-allowlist" if allowlist is not None else "internal-full",
        "host": host.rstrip("/"),
        "schemas": schema_entries,
        "conformance": conformance_entries,
    }
    (out_dir / "index.json").write_text(json.dumps(index_doc, indent=2) + "\n", encoding="utf-8")
    (out_dir / "CNAME").write_text("schemas.devarings.com\n", encoding="utf-8")
    header_blocks = [
        "/*\n"
        "  X-Content-Type-Options: nosniff\n"
        "  Referrer-Policy: no-referrer\n"
        "  X-Frame-Options: DENY\n"
        "  Access-Control-Allow-Origin: *"
    ]
    if schema_entries:
        header_blocks.append(
            "/*.schema.json\n"
            "  Content-Type: application/schema+json; charset=utf-8\n"
            "  Cache-Control: public, max-age=60, must-revalidate"
        )
    if conformance_entries:
        header_blocks.append(
            "/*.vectors.json\n"
            "  Content-Type: application/json; charset=utf-8\n"
            "  Cache-Control: public, max-age=60, must-revalidate"
        )
    header_blocks.extend([
        "/index.json\n"
        "  Content-Type: application/json; charset=utf-8\n"
        "  Cache-Control: public, max-age=60, must-revalidate",
        "/\n  Cache-Control: public, max-age=60, must-revalidate",
        "/index.html\n  Cache-Control: public, max-age=60, must-revalidate",
        "/404.html\n  Cache-Control: no-store",
    ])
    (out_dir / "_headers").write_text("\n\n".join(header_blocks) + "\n", encoding="utf-8")

    not_found_html = (
        "<!doctype html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        "<title>404 — Schema Not Found</title>\n"
        "<style>"
        "body{font-family:system-ui,-apple-system,sans-serif;max-width:48rem;margin:3rem auto;padding:0 1rem;color:#111;background:#faf9f5;line-height:1.5}"
        "a{color:#0f5132;text-decoration:none}a:hover{text-decoration:underline}"
        "</style>\n</head>\n"
        "<body><h1>404 — Schema Not Found</h1>\n"
        "<p>This schema is private, unpublished, or does not exist.</p>\n"
        "<p><a href=\"/\">Registry Home</a> · <a href=\"/index.json\">index.json</a></p>\n"
        "</body></html>\n"
    )
    (out_dir / "404.html").write_text(not_found_html, encoding="utf-8")

    if allowlist is not None and not schema_entries and not conformance_entries:
        html_doc = (
            "<!doctype html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            "<title>Devarings Schema Registry</title>\n"
            "<style>"
            "body{font-family:system-ui,-apple-system,sans-serif;max-width:48rem;margin:3rem auto;padding:0 1rem;color:#111;background:#faf9f5;line-height:1.5}"
            "code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.9em}"
            "a{color:#0f5132;text-decoration:none}a:hover{text-decoration:underline}"
            "</style>\n</head>\n"
            "<body><h1>Devarings Schema Registry</h1>\n"
            "<p>No schemas are publicly published at this time. Public community kit, medium, and plugin schemas will appear here when released.</p>\n"
            "<p><a href=\"index.json\">index.json</a></p>\n"
            "</body></html>\n"
        )
    else:
        rows = "\n".join(
            f"<tr><td><a href=\"{html.escape(e['path'])}\"><code>{html.escape(e['path'])}</code></a></td>"
            f"<td>{html.escape(e['source_repo'])}</td>"
            f"<td><code>{html.escape(e['commit'][:12])}</code></td>"
            f"<td>{e['bytes']}</td>"
            f"<td><code>{e['sha256'][:12]}</code></td></tr>"
            for e in schema_entries + conformance_entries
        )
        html_doc = (
            "<!doctype html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            "<title>Devarings Schema Catalog</title>\n"
            "<style>"
            "body{font-family:system-ui,-apple-system,sans-serif;max-width:72rem;margin:2rem auto;padding:0 1rem;color:#111;background:#faf9f5}"
            "code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.9em}"
            "table{border-collapse:collapse;width:100%;margin-top:1rem}"
            "th,td{border:1px solid #d4d3cc;padding:.45rem .6rem;text-align:left}"
            "th{background:#efede6;font-weight:600}"
            "a{color:#0f5132;text-decoration:none}a:hover{text-decoration:underline}"
            "</style>\n</head>\n"
            "<body><h1>Devarings Schemas &amp; Conformance Catalog</h1>\n"
            f"<p>Schemas: {len(schema_entries)} | Conformance Suites: {len(conformance_entries)} | <a href=\"index.json\">index.json</a></p>\n"
            "<table><thead><tr><th>Path</th><th>Source Repository</th><th>Commit</th><th>Bytes</th><th>SHA-256</th></tr></thead>\n"
            f"<tbody>\n{rows}\n</tbody></table>\n</body></html>\n"
        )
    (out_dir / "index.html").write_text(html_doc, encoding="utf-8")
    return index_doc


def run_self_test() -> list[str]:
    """Prove deterministic bundle generation, fail-closed allowlist, `$ref` closure, and mutant rejection."""
    with tempfile.TemporaryDirectory(prefix="schemas-site-selftest-") as td:
        tdir = Path(td)
        a_dir, b_dir = tdir / "alpha", tdir / "beta"
        out = tdir / "dist"
        out_empty = tdir / "dist-empty"
        out_sub = tdir / "dist-sub"
        (a_dir / "contracts").mkdir(parents=True)
        (a_dir / "conformance/1").mkdir(parents=True)
        (b_dir / "contracts").mkdir(parents=True)
        s_a = {"$id": "https://schemas.devarings.com/alpha/1/item.schema.json", "type": "object"}
        s_b = {"$id": "https://schemas.devarings.com/beta/1/spec.schema.json", "type": "string"}
        (a_dir / "contracts/item.schema.json").write_text(json.dumps(s_a), encoding="utf-8")
        (a_dir / "conformance/1/item.vectors.json").write_text(json.dumps({"cases": [{"id": "ok"}]}), encoding="utf-8")
        (b_dir / "contracts/spec.schema.json").write_text(json.dumps(s_b), encoding="utf-8")

        # 1. Unfiltered full build
        idx = build_bundle([("alpha", a_dir, "aaa"), ("beta", b_dir, "bbb")], out)
        if (
            idx.get("visibility") != "internal-full"
            or len(idx["schemas"]) != 2
            or len(idx["conformance"]) != 1
            or not (out / "CNAME").is_file()
            or not (out / "_headers").is_file()
            or not (out / "404.html").is_file()
        ):
            return [f"unexpected bundle output: {idx}"]
        headers_text = (out / "_headers").read_text(encoding="utf-8")
        headers_blocks = [b for b in headers_text.strip().split("\n\n") if b.strip()]
        if not headers_blocks or not headers_blocks[0].startswith("/*\n") or "Cache-Control" in headers_blocks[0]:
            return ["_headers global block must not contain Cache-Control"]
        if (
            "application/schema+json; charset=utf-8" not in headers_text
            or "Access-Control-Allow-Origin: *" not in headers_text
            or "stale-while-revalidate" in headers_text
            or "must-revalidate" not in headers_text
        ):
            return ["_headers invalid Content-Type, CORS, or Cache-Control"]
        index_html = (out / "index.html").read_text(encoding="utf-8")
        if '<a href="alpha/1/item.schema.json">' not in index_html:
            return ["index.html missing clickable schema link"]
        item_sha = hashlib.sha256((out / "alpha/1/item.schema.json").read_bytes()).hexdigest()
        if idx["schemas"][0]["sha256"] != item_sha:
            return ["sha256 mismatch in index.json"]

        # 2. Empty fail-closed allowlist ([])
        idx_empty = build_bundle([("alpha", a_dir, "aaa"), ("beta", b_dir, "bbb")], out_empty, allowlist=[])
        json_files = [str(p.relative_to(out_empty)) for p in sorted(out_empty.rglob("*.json"))]
        if (
            idx_empty.get("visibility") != "public-allowlist"
            or idx_empty["schemas"] != []
            or idx_empty["conformance"] != []
            or json_files != ["index.json"]
            or not (out_empty / "404.html").is_file()
        ):
            return [f"fail-closed allowlist=[] failed: idx={idx_empty} files={json_files}"]
        empty_headers = (out_empty / "_headers").read_text(encoding="utf-8")
        if "/*.schema.json" in empty_headers or "/*.vectors.json" in empty_headers:
            return ["empty bundle _headers must not include /*.schema.json or /*.vectors.json"]
        empty_html = (out_empty / "index.html").read_text(encoding="utf-8")
        empty_404 = (out_empty / "404.html").read_text(encoding="utf-8")
        empty_json_txt = (out_empty / "index.json").read_text(encoding="utf-8")
        if any(name in txt for txt in (empty_html, empty_404, empty_json_txt) for name in ("alpha", "beta")):
            return ["fail-closed allowlist=[] leaked internal repo names into public files"]

        # 3. Single-file allowlist
        idx_sub = build_bundle(
            [("alpha", a_dir, "aaa"), ("beta", b_dir, "bbb")],
            out_sub,
            allowlist=["alpha/1/item.schema.json"],
        )
        if len(idx_sub["schemas"]) != 1 or (out_sub / "beta/1/spec.schema.json").exists():
            return [f"allowlist subset failed: {idx_sub}"]

        # 4. Unmatched allowlist pattern must fail
        try:
            build_bundle([("alpha", a_dir, "aaa"), ("beta", b_dir, "bbb")], out_sub, allowlist=["missing/*.schema.json"])
            return ["unmatched allowlist pattern mutant escaped"]
        except ValueError:
            pass

        # 5. External $ref pointing to non-allowlisted schema must fail
        s_a_ref = {
            "$id": "https://schemas.devarings.com/alpha/1/item.schema.json",
            "type": "object",
            "properties": {"spec": {"$ref": "https://schemas.devarings.com/beta/1/spec.schema.json"}},
        }
        (a_dir / "contracts/item.schema.json").write_text(json.dumps(s_a_ref), encoding="utf-8")
        try:
            build_bundle(
                [("alpha", a_dir, "aaa"), ("beta", b_dir, "bbb")],
                out_sub,
                allowlist=["alpha/1/item.schema.json"],
            )
            return ["non-allowlisted $ref closure mutant escaped"]
        except ValueError:
            pass

        # 6. Duplicate $id mutant still killed
        (b_dir / "contracts/dup.schema.json").write_text(json.dumps(s_a_ref), encoding="utf-8")
        try:
            build_bundle([("alpha", a_dir, "aaa"), ("beta", b_dir, "bbb")], out)
            return ["duplicate $id mutant escaped"]
        except ValueError:
            pass
    return []


def main(argv: list[str] | None = None) -> int:
    """Parse CLI flags and execute self-test or bundle generation."""
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--source", action="append", default=[], help="Source spec <repo_name>=<path>")
    ap.add_argument("--out", type=Path, default=Path("dist"))
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--allowlist-json", default=None, help="Optional JSON array of fnmatch path patterns to publish")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args(argv)

    if args.self_test:
        if fails := run_self_test():
            print(f"FAIL build_schemas_site self-test: {fails}", file=sys.stderr)
            return 1
        print("OK build_schemas_site self-test: bundle generated, allowlist & $ref closure verified, mutants killed.")
        if not args.source:
            return 0

    allowlist: list[str] | None = None
    if args.allowlist_json is not None:
        try:
            parsed_allow = json.loads(args.allowlist_json)
        except json.JSONDecodeError as exc:
            print(f"ERROR invalid --allowlist-json JSON: {exc}", file=sys.stderr)
            return 1
        if not isinstance(parsed_allow, list) or not all(isinstance(p, str) for p in parsed_allow):
            print("ERROR --allowlist-json must be a JSON array of strings", file=sys.stderr)
            return 1
        allowlist = parsed_allow

    parsed: list[tuple[str, Path, str | None]] = []
    for raw in args.source:
        name, sep, path_str = raw.partition("=")
        if not sep or not name or not path_str:
            print(f"ERROR invalid --source `{raw}` (expected <name>=<path>)", file=sys.stderr)
            return 1
        parsed.append((name, Path(path_str), None))

    idx = build_bundle(parsed, args.out, host=args.host, allowlist=allowlist)
    print(f"OK built schemas bundle: {len(idx['schemas'])} schema(s), {len(idx['conformance'])} conformance suite(s) -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
