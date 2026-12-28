"""Build a private, reproducible, offline evidence snapshot without publishing it."""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from pathlib import Path

import jsonschema

from .drawing_store import find_drawings, inspect_drawing
from .evidence import project, shared_findings
from .pipeline_common import (
    PROJECT_ROOT,
    canonical_json_bytes,
    load_json,
    sanitize_output_stem,
    sha256_bytes,
    sha256_file,
    write_bytes_if_changed,
    write_json_if_changed,
)
from .render_description import render_markdown
from .validate_description import validate_native


def fingerprint(data) -> str:
    return sha256_bytes(canonical_json_bytes(data))


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key {key}")
        result[key] = value
    return result


def _code_hashes():
    def hash_files(*names):
        return fingerprint({name: sha256_file(PROJECT_ROOT / name) for name in names})

    return {
        "drawing_rules": hash_files("scripts/drawing_store.py", "scripts/fetch_schematics.py"),
        "generator": hash_files(
            "scripts/build_evidence.py",
            "scripts/render_description.py",
            "scripts/pipeline_common.py",
            "scripts/evidence.py",
        ),
        "validation_rules": hash_files(
            "scripts/semantic_checks.py",
            "scripts/validate_description.py",
            "schemas/schematic-description.schema.json",
            "schemas/schematic-bindings.schema.json",
        ),
    }


def _json_lines(items):
    return b"".join(
        (
            json.dumps(item, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))
            + "\n"
        ).encode()
        for item in items
    )


def _snapshot(facts: Path, bindings: dict):
    raw, docs = {}, {}
    schema = load_json(PROJECT_ROOT / "schemas/schematic-description.schema.json")
    for path in sorted(facts.glob("*.json")):
        payload = path.read_bytes()
        data = json.loads(payload, object_pairs_hook=unique_pairs)
        if errors := validate_native(data, schema):
            raise ValueError(f"{path.name}: {errors[:3]}")
        pid = data["product"]["product_id"]
        if not re.fullmatch("[A-Za-z0-9][A-Za-z0-9._-]+", pid) or pid in docs:
            raise ValueError(f"{path.name}: unsafe or duplicate product id {pid}")
        docs[pid], raw[pid] = data, payload
    if not docs:
        raise ValueError("No native facts found")
    if unknown := bindings.keys() - docs.keys():
        raise ValueError(f"Unknown product bindings: {sorted(unknown)}")
    return raw, docs


def _drawings(out, docs, bindings, roots, previous, old, rules, copy_objects):
    wanted = {a["sha256"] for d in docs.values() for a in d["schematic_assets"]}
    for binding in bindings.values():
        wanted.update(binding.get("assets", {}))
    sources = find_drawings(roots, wanted)
    index = {}
    for sha in sorted(wanted):
        if sha not in sources:
            index[sha] = {"object_verified": False}
            continue
        target = out / "drawings" / f"{sha}.json"
        drawing = None
        if (
            previous
            and not copy_objects
            and old.get("rules", {}).get("drawing_rules") == rules["drawing_rules"]
        ):
            prior = previous / "drawings" / f"{sha}.json"
            if prior.is_file() and sha256_file(prior) == old.get("drawings", {}).get(sha, {}).get(
                "transcript_sha256"
            ):
                drawing = load_json(prior)
        if drawing is None:
            drawing = inspect_drawing(sources[sha], sha, copy_to=out / "objects" if copy_objects else None)
        write_json_if_changed(target, drawing)
        index[sha] = {
            "object_verified": True,
            "format": drawing["format"],
            "page_hashes": {str(p["page"]): p["page_sha256"] for p in drawing["pages"]},
            "transcript_sha256": sha256_file(target),
        }
    return index


def _bind(doc, binding, drawings, reviews):
    pid = doc["product"]["product_id"]
    bound = binding.get("assets", {})
    source = {a["sha256"]: a for a in doc["schematic_assets"]}
    assets = {}
    for sha in sorted(source.keys() | bound.keys()):
        original, current = source.get(sha, {}), bound.get(sha, {})
        drawing = drawings[sha]
        flags = []
        if not drawing["object_verified"]:
            flags.append("missing_object")
        if "assets" in binding and sha not in bound:
            flags.append("source_not_bound")
        if sha not in source:
            flags.append("additional_drawing")
        if current.get("source_url") and original and current["source_url"] != original["source_url"]:
            flags.append("url_changed")
        if drawing["object_verified"]:
            pages = set(map(int, drawing["page_hashes"]))
            for entry in [current, original]:
                if set(entry.get("pages", [])) - pages:
                    raise ValueError(f"{pid}: drawing {sha} references a nonexistent page")
        if current.get("skus") and binding.get("skus") and not set(current["skus"]) <= set(binding["skus"]):
            raise ValueError(f"{pid}: incompatible asset SKU scope")
        assets[sha] = {**current, **drawing, "original": original, "issues": flags}
        if flags:
            reviews.append({"product_id": pid, "sha256": sha, "reasons": flags, "status": "asset"})
    return assets


def _review_scopes(doc, binding, assets, rules, previous):
    """A review is local to the exact claim and its applicable edition.

    When a prior review is supplied, a new review_rev is required to accept a
    changed claim. Retain the last accepted hash across subsequent builds.
    """
    scopes, expired = {}, set()
    for owner in binding.get("approved", []):
        claims = [r for r in doc["facts"] if r["id"] == owner]
        claims += [r for r in doc["components"] if "component:" + r["reference"] == owner]
        drawings = {ev["asset_sha256"] for r in claims for ev in r["evidence"]}
        identity = {
            "product": doc["product"],
            "claims": claims,
            "context": {
                k: v for k, v in binding.items() if k not in {"assets", "approved", "regions", "hold"}
            },
            "assets": {sha: assets[sha] for sha in drawings},
            "regions": [box for box in binding.get("regions", []) if box["id"] == owner],
            "rules": rules["validation_rules"],
        }
        scope = {"sha256": fingerprint(identity), "review_rev": binding.get("review_rev")}
        prior = previous.get("review_scopes", {}).get(owner)
        if prior and prior != scope and prior["review_rev"] == scope["review_rev"]:
            expired.add(owner)
            scope = prior
        scopes[owner] = scope
    return scopes, expired


def _output_names(docs):
    stems = {pid: sanitize_output_stem(d["product"]["product_name"]) for pid, d in docs.items()}
    counts = Counter(stem.casefold() for stem in stems.values())
    names = {
        pid: (stem if counts[stem.casefold()] == 1 else stem + "--" + pid[-8:]) + ".md"
        for pid, stem in stems.items()
    }
    if len({name.casefold() for name in names.values()}) != len(names):
        raise ValueError("Duplicate Markdown filenames")
    return names


def build(
    facts: Path,
    output: Path,
    *,
    bindings: dict | None = None,
    objects=(),
    previous: Path | None = None,
    copy_objects: bool = False,
) -> dict:
    """Use a clean, separate output directory. --previous is a read-only baseline."""
    bindings = {} if bindings is None else bindings
    schema = load_json(PROJECT_ROOT / "schemas/schematic-bindings.schema.json")
    jsonschema.Draft202012Validator(schema).validate(bindings)
    output = output.resolve()
    for source in (facts, *objects, *([previous] if previous else [])):
        if output.is_relative_to(source.resolve()) or source.resolve().is_relative_to(output):
            raise ValueError(f"Separate input and output directories required: {source}")
    if output.exists() and any(output.iterdir()):
        raise ValueError("Use a new output directory and --previous for the old snapshot")
    raw, docs = _snapshot(facts, bindings)
    names = _output_names(docs)
    rules = _code_hashes()
    old = load_json(previous / "manifest.json") if previous else {}
    index = _drawings(output, docs, bindings, objects, previous, old, rules, copy_objects)
    shared, conflicts = shared_findings(docs)
    products, reviews, relations = {}, [], []
    by_product = {pid: [] for pid in docs}
    for conflict in conflicts:
        for claim in conflict["claims"]:
            by_product[claim["product_id"]].append(conflict)

    for pid, original in sorted(docs.items()):
        binding = bindings.get(pid, {})
        assets = _bind(original, binding, index, reviews)
        previous_item = old.get("products", {}).get(pid, {})
        scopes, expired = _review_scopes(original, binding, assets, rules, previous_item)
        for owner in expired:
            shared[pid].setdefault(owner, []).append("approval_expired")
        data, rows, issues = project(original, binding, assets, shared.get(pid, {}))
        reviews.extend(issues)
        relations.extend(rows)
        dependencies = {
            **rules,
            "source_facts": sha256_bytes(raw[pid]),
            "source_product": fingerprint(
                [
                    data["product"],
                    {
                        k: v
                        for k, v in binding.items()
                        if k not in {"assets", "protocols", "regions", "approved", "review_rev", "hold"}
                    },
                ]
            ),
            "protocols": fingerprint(binding.get("protocols", {})),
            "assets": fingerprint(assets),
            "review": fingerprint(
                [scopes, sorted(expired), binding.get("regions", []), binding.get("hold", [])]
            ),
            "shared_drawing_claims": fingerprint(by_product[pid]),
            "filename": fingerprint(names[pid]),
        }
        prior = previous_item.get("dependencies", {})
        changed = sorted(k for k in dependencies if dependencies[k] != prior.get(k))
        detail = {
            "schema_version": 1,
            "product": data["product"],
            "binding": binding,
            "assets": assets,
            "dependencies": dependencies,
            "records": rows,
            "needs_review": data["needs_review"],
            "issues": issues,
        }
        files = {
            f"original/{pid}.json": raw[pid],
            f"evidence/{pid}.json": canonical_json_bytes(detail),
            f"artifacts/facts/{pid}.json": (
                json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
            ).encode(),
            "generated_docs/" + names[pid]: render_markdown(data).encode(),
        }
        for path, content in files.items():
            write_bytes_if_changed(output / path, content)
        products[pid] = {
            "dependencies": dependencies,
            "changed": changed,
            "review_scopes": scopes,
            "action": "new" if not prior else "update" if changed else "unchanged",
            "files": {k: sha256_bytes(v) for k, v in files.items()},
            "counts": {
                "components": len(data["components"]),
                "facts": len(data["facts"]),
                "uncertain": sum(f["confidence"] == "uncertain" for f in data["facts"]),
                "held": sum(r["status"] == "held" for r in issues),
            },
        }

    # Private audit stream retains uncertain rows. Only eligible records enter the separate search stream.
    searchable = [
        row
        for row in relations
        if row["review_status"] in {"reviewed", "legacy"}
        and all(ev["object_verified"] for ev in row["evidence"])
    ]
    exports = {
        "relations.jsonl": _json_lines(relations),
        "search.jsonl": _json_lines(searchable),
        "review.json": canonical_json_bytes({"issues": reviews, "shared_drawings": conflicts}),
    }
    for path, content in exports.items():
        write_bytes_if_changed(output / path, content)
    manifest = {
        "schema_version": 1,
        "products": products,
        "drawings": index,
        "rules": rules,
        "files": {k: sha256_bytes(v) for k, v in exports.items()},
        "removed": sorted(set(old.get("products", {})) - set(products)),
        "summary": {
            "products": len(products),
            "drawings": len(index),
            "verified_objects": sum(item["object_verified"] for item in index.values()),
            "relations": len(relations),
            "searchable": len(searchable),
            "kinds": dict(Counter(r["kind"] for r in relations)),
            "shared_differences": len(conflicts),
            "issues": len(reviews),
            "held": sum(r["status"] == "held" for r in reviews),
            "actions": dict(Counter(p["action"] for p in products.values())),
        },
    }
    write_json_if_changed(output / "manifest.json", manifest)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--facts", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--bindings", type=Path)
    parser.add_argument("--objects", type=Path, action="append", default=[])
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--copy-objects", action="store_true")
    args = parser.parse_args()
    bindings = json.loads(args.bindings.read_bytes(), object_pairs_hook=unique_pairs) if args.bindings else {}
    result = build(
        args.facts,
        args.output,
        bindings=bindings,
        objects=args.objects,
        previous=args.previous,
        copy_objects=args.copy_objects,
    )
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
