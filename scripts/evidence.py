"""Create bounded evidence records and the human-readable projection from the same facts."""

from __future__ import annotations

import copy
import re
from collections import defaultdict

from .semantic_checks import (
    HOLD,
    PIN,
    REF,
    SPAN,
    assembly_marker,
    findings,
    pin_fields,
    pin_target,
    quantity,
    single_reference,
)


def _id(row: dict) -> str:
    return row["id"] if "id" in row else "component:" + row["reference"]


def _regions(data: dict, binding: dict) -> dict:
    valid = {
        (_id(row), ev["asset_sha256"], ev["page"])
        for row in data["components"] + data["facts"]
        for ev in row["evidence"]
    }
    result = defaultdict(list)
    held = [{**h, "id": "component:" + h["ref"]} for h in binding.get("hold", [])]
    for box in binding.get("regions", []) + held:
        key = box["id"], box["sha256"], box["page"]
        x, y, w, h = box["region"]
        if (
            key not in valid
            or type(box["page"]) is not int
            or not all(type(v) in {int, float} for v in (x, y, w, h))
            or not (0 <= x < x + w <= 1.000001 and 0 <= y < y + h <= 1.000001)
        ):
            raise ValueError(f"Unknown or invalid region {key}")
        result[key].append(box)
    missing = set(binding.get("approved", [])) - {k[0] for k in result}
    if missing:
        raise ValueError(f"Review needs a matching drawing, page and region: {sorted(missing)}")
    return result


def _part_holds(data: dict, binding: dict) -> dict:
    """Address one part-number cell by drawing, page, designator and current text."""
    result = {}
    for item in binding.get("hold", []):
        hits = [
            i
            for i, c in enumerate(data["components"])
            if c["reference"] == item["ref"]
            and c["part_number"] == item["old"]
            and any(e["asset_sha256"] == item["sha256"] and e["page"] == item["page"] for e in c["evidence"])
        ]
        if item["product"] != data["product"]["product_name"] or len(hits) != 1 or hits[0] in result:
            raise ValueError(f"Invalid or ambiguous part-number hold: {item['ref']}")
        index = hits[0]
        part = data["components"][index]
        review_id = f"audit.part-{index}"
        while any(r["id"] == review_id for r in data["needs_review"]):
            review_id += ".review"
        result[index] = {
            "id": review_id,
            "fact_id": None,
            "question": f"{item['ref']} 的料号需回图核对。原稿 {item['old']}，图面候选 {item['new']}",
            "reason": item["note"],
            "evidence": part["evidence"],
        }
    return result


def _canonical_pins(fact: dict) -> None:
    attrs = fact["attributes"]
    ref = single_reference(fact)
    if not ref:
        return
    pins, names, issues = pin_fields(attrs)
    if not (pins or names) or set(issues) - {
        "partial_pinout",
        "incomplete_pinout",
        "unresolved_pin_range",
        "duplicate_pin",
        "pin_without_net",
    }:
        return
    # Preserve literal grouped values, but do not retain a second pin_1 spelling.
    output = {"reference": ref}
    for number in sorted(pins.keys() | names.keys()):
        if number in pins:
            output[f"pin{number}"] = pins[number]
        if number in names:
            output[f"pin{number}_name"] = names[number]
    output.update({k: v for k, v in attrs.items() if not PIN.fullmatch(k) and k != "reference"})
    fact["attributes"] = output


def _review(data: dict, fact: dict, reasons: list[str]) -> None:
    fact["confidence"] = "uncertain"
    key = f"audit.{fact['id']}"
    existing = {item["id"] for item in data["needs_review"]}
    while key in existing:
        key += ".review"
    data["needs_review"].append(
        {
            "id": key,
            "fact_id": fact["id"],
            "question": f"请按原图复核 {fact['subject']} 的标注和连接",
            "reason": "自动检查发现 " + "、".join(reasons) + "，复核前不作确定规格。",
            "evidence": fact["evidence"],
        }
    )


def _evidence(row: dict, regions: dict, assets: dict) -> list[dict]:
    results = []
    for ev in row["evidence"]:
        sha = ev["asset_sha256"]
        drawing = assets[sha]
        boxes = regions.get((_id(row), sha, ev["page"]), [])
        results.append(
            {
                **ev,
                "regions": [box["region"] for box in boxes],
                "role": drawing.get("role"),
                "version": drawing.get("version"),
                "skus": drawing.get("skus"),
                "page_sha256": drawing.get("page_hashes", {}).get(str(ev["page"])),
                "in_scope": "source_not_bound" not in drawing["issues"]
                and ev["page"] in drawing.get("pages", [ev["page"]]),
                "object_verified": drawing["object_verified"],
            }
        )
    return results


def _fields(row: dict, ref: str | None):
    if "id" not in row:
        q = quantity(row["part_number"])
        yield {
            "kind": "component",
            "raw": row["part_number"],
            "role": row["role"],
            **{k: v for k, v in q.items() if k != "reference"},
        }
        return
    attrs = row["attributes"]
    yield {
        "kind": "fact",
        "raw": row["statement"],
        "subject": row["subject"],
        "category": row["category"],
        "attributes": attrs,
    }
    pins, names, _ = pin_fields(attrs)
    if ref:
        for pin in sorted(pins.keys() | names.keys()):
            raw = pins.get(pin)
            connection, net, endpoint = pin_target(raw)
            yield {
                "kind": "pin",
                "raw": raw,
                "pin": pin,
                "pin_name": names.get(pin),
                "net": net,
                "endpoint": endpoint,
                "connection": connection,
            }
    for key, raw in attrs.items():
        if PIN.fullmatch(key) or SPAN.fullmatch(key):
            continue
        q = quantity(raw)
        if q and not re.search(
            r"(?:^|_)(?:pin\d*|rail|net|ground|source|destination|part_number|documented)(?:_|$)",
            key,
            re.IGNORECASE,
        ):
            yield {"kind": "quantity", "key": key, "raw": raw, **q, "reference": q["reference"] or ref}


def _assembly(row: dict, ref: str | None, component_markers: dict) -> str | None:
    if not ref:
        return None
    if "id" not in row:
        return assembly_marker(row.get("part_number"))
    attrs = row["attributes"]
    for key in ("assembly", "population"):
        text = str(attrs.get(key, "")).strip()
        if text.upper() in {"NC", "DNP", "DNI"}:
            return text.upper()
        if text.casefold() in {"not mount", "not populated", "not installed"}:
            return "DNP"
    if len(row["evidence"]) == 1:
        ev = row["evidence"][0]
        return component_markers.get((ev["asset_sha256"], ev["page"], ref))
    return None


def project(original: dict, binding: dict, assets: dict, extra_issues: dict) -> tuple[dict, list, list]:
    """Return a schema-v1 compatible projection, records (including review-only), and diagnostics."""
    data = copy.deepcopy(original)
    pid = data["product"]["product_id"]
    issues = findings(data)
    regions = _regions(data, binding)
    part_holds = _part_holds(data, binding)
    markers = {}
    for c in data["components"]:
        owner = _id(c)
        if HOLD.intersection(issues.get(owner, []) + extra_issues.get(owner, [])):
            continue
        if len(c["evidence"]) == 1 and (marker := assembly_marker(c["part_number"])):
            ev = c["evidence"][0]
            markers[ev["asset_sha256"], ev["page"], c["reference"]] = marker

    records, reviews = [], []
    for index, row in enumerate(data["components"] + data["facts"]):
        owner = _id(row)
        evidence = _evidence(row, regions, assets)
        reasons = sorted(set(issues.get(owner, [])) | set(extra_issues.get(owner, [])))
        if index in part_holds:
            reasons.append("part_number_held")
        skus = binding.get("skus", [data["product"]["sku"]] if data["product"]["sku"] else [])
        limits = [ev["skus"] for ev in evidence if ev["skus"] is not None]
        if limits:
            skus = [sku for sku in skus if all(sku in limit for limit in limits)]
        if not all(ev["in_scope"] for ev in evidence) or (limits and not skus):
            reasons.append("scope_changed")
        held = sorted(HOLD.intersection(reasons))
        confidence = row.get("confidence", "confirmed")
        if held and "id" in row and confidence == "confirmed":
            _review(data, row, held)
        if "id" in row and row["confidence"] == "confirmed":
            _canonical_pins(row)
        ref = single_reference(row) if "id" in row else row["reference"]
        if ref and not REF.fullmatch(ref):
            ref = None
        assembly = _assembly(row, ref, markers)
        verified = all(ev["object_verified"] for ev in evidence)
        approved = owner in binding.get("approved", []) and verified and all(ev["regions"] for ev in evidence)
        status = (
            "held"
            if held
            else "uncertain"
            if confidence != "confirmed"
            else "reviewed"
            if approved
            else "legacy"
        )
        if owner in binding.get("approved", []) and not approved:
            reasons.append("unverified_review")
        if reasons or status in {"uncertain", "held"}:
            reviews.append(
                {
                    "product_id": pid,
                    "id": owner,
                    "status": status,
                    "reasons": reasons,
                    "evidence": evidence,
                    "questions": [part_holds[index]]
                    if index in part_holds
                    else [entry for entry in data["needs_review"] if entry["fact_id"] == owner],
                }
            )
        base = {
            "product_id": pid,
            "skus": skus,
            "hardware_version": binding.get("hardware_version"),
            "fact_id": owner,
            "row": index,
            "source_type": "schematic",
            "review_status": status,
            "source_confidence": confidence,
            "confidence": "uncertain" if held else confidence,
            "evidence": evidence,
            "reference": ref,
            "assembly": assembly,
            "pin": None,
            "pin_name": None,
            "net": None,
            "endpoint": None,
            "connection": None,
            "value": None,
            "unit": None,
        }
        for field in _fields(row, ref):
            item = {**base, **field}
            if item["reference"] != ref:
                # An L1 quantity in a U1 record is not a property of U1.
                item["assembly"] = None
            records.append(item)
        if held and "id" not in row:
            if value := row["part_number"]:
                safe = [k for k in data["keywords"] if value not in k]
                for key in (data["product"]["product_name"], pid, "原理图", "待核"):
                    if len(safe) < 3 and key not in safe:
                        safe.append(key)
                data["keywords"] = safe
            if held == ["part_number_held"]:
                row["part_number"] = None
                row["evidence"] = [
                    {**ev, "locator": ev["locator"].replace(value, "（型号待核）")} for ev in row["evidence"]
                ]
                continue
            row.update(
                part_number=None,
                role="器件标注待核，请按当前产品版本核对原图。",
                evidence=[
                    {**ev, "locator": f"位号 {row['reference']}，原定位见复核清单"} for ev in row["evidence"]
                ],
            )
    for entry in data["needs_review"]:
        if entry["fact_id"] is None:
            reviews.append(
                {
                    "product_id": pid,
                    "id": entry["id"],
                    "status": "open",
                    "reasons": [entry["reason"]],
                    "questions": [entry],
                    "evidence": entry["evidence"],
                }
            )
    data["needs_review"].extend(part_holds.values())
    return data, records, reviews


def shared_findings(documents: dict) -> tuple[dict, list]:
    """Group ids reference the *same drawing page*. Never vote or share authorization."""
    groups = defaultdict(list)
    for pid, data in documents.items():
        for row in data["components"]:
            if len(row["evidence"]) != 1 or not REF.fullmatch(row["reference"]) or not row["part_number"]:
                continue
            ev = row["evidence"][0]
            groups[ev["asset_sha256"], ev["page"], row["reference"]].append((pid, row["part_number"]))
    issues, conflicts = defaultdict(dict), []
    for (sha, page, ref), occurrences in sorted(groups.items()):
        if len({model for pid, model in occurrences}) < 2:
            continue
        conflicts.append(
            {
                "sha256": sha,
                "page": page,
                "reference": ref,
                "claims": [{"product_id": pid, "raw": model} for pid, model in occurrences],
            }
        )
        for pid, model in occurrences:
            issues[pid]["component:" + ref] = ["shared_model_difference"]
    return issues, conflicts
