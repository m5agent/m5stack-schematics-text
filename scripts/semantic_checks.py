"""Conservative, page-scoped checks for native schematic facts. No netlist inference."""

from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal
from typing import Any

REF = re.compile(r"[A-Za-z]{1,6}\d{1,5}[A-Za-z]?")
LEADING_REF = r"^((?:[JUPKMXS]|JP|FPC|CON|BUS|CN|USB|MD|EPD|KF)\d{1,4})"
PIN = re.compile(r"pin_?(\d{1,5})(?:_(name))?", re.IGNORECASE)
SPAN = re.compile(r"pins?_?(\d{1,5})_(\d{1,5})", re.IGNORECASE)
NET = re.compile(r"[A-Za-z0-9+._#~-]+")
LIMIT = 4096
MULTIPLIERS = {
    "p": -12,
    "n": -9,
    "u": -6,
    "U": -6,
    "μ": -6,
    "µ": -6,
    "m": -3,
    "": 0,
    "k": 3,
    "K": 3,
    "M": 6,
    "G": 9,
}
# Accept only literal quantities. Never parse a rail name, part number, range or ratio as a rating.
QUANTITY = re.compile(
    r"(?:(?P<ref>[A-Z]{1,6}\d{1,5})\s*[:= ]\s*)?"
    r"(?P<value>[+-]?\d{1,16}(?:\.\d{1,16})?)\s*(?P<prefix>[pnuUμµmkKMG]?)"
    r"(?P<unit>H|F|V|A|Hz|Ω|ohm|Ohm|W|s)"
)
MARKER = re.compile(r"(?:^|[/\(（\s])(NC|DNP|DNI|D\.N\.P\.?)\s*[)）]?$", re.IGNORECASE)


def _scalar(raw: Any) -> dict:
    match = QUANTITY.fullmatch(str(raw).strip())
    if not match:
        return {}
    unit = match["unit"]
    value = Decimal(match["value"]).scaleb(MULTIPLIERS[match["prefix"]])
    return {
        "reference": match["ref"],
        "value": format(value, "f"),
        "unit": "Ω" if unit in {"ohm", "Ohm"} else unit,
    }


def quantity(raw: Any) -> dict:
    """Strict component label with optional secondary ratings and a literal size code."""
    first, *suffixes = str(raw).strip().split("/")
    result = _scalar(first)
    if not result or not suffixes:
        return result
    if result["unit"] not in {"F", "H", "Ω"} or len(suffixes) > 3:
        return {}
    for token in suffixes:
        text = token.strip()
        if re.fullmatch(r"\d{4}", text) and "package" not in result:
            # Preserve the printed suffix as a code only, not a footprint dimension.
            result["package"] = text
            continue
        rating = _scalar(text)
        if not rating or rating["reference"] or rating["unit"] not in {"V", "A", "W"}:
            return {}
        ratings = result.setdefault("ratings", [])
        if any(r["unit"] == rating["unit"] for r in ratings):
            return {}
        ratings.append({"raw": text, "value": rating["value"], "unit": rating["unit"]})
    return result


def assembly_marker(text: Any) -> str | None:
    m = MARKER.search(str(text).strip())
    return m[1].upper().replace(".", "") if m else None


def single_reference(fact: dict) -> str | None:
    attrs = fact["attributes"]
    if "reference" in attrs:
        value = str(attrs["reference"]).strip()
        return value if REF.fullmatch(value) else None
    for source in [attrs.get("connector_reference"), attrs.get("connector"), fact["subject"]]:
        if not source:
            continue
        # Do not assign a group such as J1/J2 or J1、J3 to its first member.
        first = re.match(LEADING_REF + r"(?:$|\s|[：:（(])", str(source).strip())
        if first and not re.search(r"(?:[/、，,&]|\s)\s*[A-Z]{1,6}\d+[A-Z]?(?![A-Za-z0-9])", str(source)):
            return first[1]
    if first := re.match(LEADING_REF + r"\s+pins?\s*\d", fact.get("statement", "")):
        return first[1]
    return None


def _range_values(raw: Any, start: int, end: int) -> tuple[list[str], str | None]:
    """Only expand complete, explicitly numbered runs. Do not guess the order of differential pairs."""
    if start < 1 or end > LIMIT or start > end:
        return [], "invalid_pin_range"
    tokens = [t.strip() for t in re.split(r"[,，;；、]", str(raw))]
    if len(tokens) == 1 and start != end:
        return [], "unresolved_pin_range"
    if len(tokens) != end - start + 1:
        if any("/" in t for t in tokens):
            return [], "unresolved_pin_range"
        return [], "pin_range_length"
    numbered = [re.fullmatch(r"(?:pin)?(\d+)(?:\s*[:=：]\s*|\s+)(.+)", t, re.IGNORECASE) for t in tokens]
    if any(numbered):
        if not all(m and int(m[1]) == i for i, m in enumerate(numbered, start)):
            return [], "pin_range_order"
        return [m[2].strip() for m in numbered if m], None
    # A comma-separated list of the right length may run in the opposite
    # direction on a mirrored header. Keep the list, never guess pin numbers.
    return [], "unresolved_pin_range"


def pin_fields(attrs: dict) -> tuple[dict, dict, list[str]]:
    pins, names, problems = {}, {}, []

    def add(number: int, value: Any, *, name: bool = False) -> None:
        target = names if name else pins
        if number < 1 or number > LIMIT:
            problems.append("invalid_pin_number")
        elif number in target:
            problems.append("duplicate_pin" if target[number] == value else "contradictory_pin")
        else:
            target[number] = value

    for key, value in attrs.items():
        if match := PIN.fullmatch(key):
            add(int(match[1]), value, name=bool(match[2]))
        elif match := SPAN.fullmatch(key):
            start, end = int(match[1]), int(match[2])
            values, problem = _range_values(value, start, end)
            if problem:
                problems.append(problem)
            else:
                for i, net in enumerate(values, start):
                    add(i, net)
    if set(names) - set(pins):
        problems.append("pin_without_net")
    if "pin_count" in attrs:
        count = str(attrs["pin_count"])
        if not re.fullmatch(r"[1-9]\d{0,4}", count) or int(count) > LIMIT:
            problems.append("invalid_pin_count")
        elif any(i > int(count) for i in set(pins) | set(names)):
            problems.append("pin_exceeds_count")
        elif pins and len(pins) != int(count):
            problems.append("incomplete_pinout")
    elif pins and len(pins) > 1 and len(pins) != max(pins):
        problems.append("partial_pinout")
    return pins, names, problems


def location_issue(item: dict, split_pages: set[str]) -> str | None:
    locator = item["locator"].strip()
    if not locator or locator.casefold() in {"unknown", "n/a", "tbd", "?", "-", "未知", "待定"}:
        return "missing_locator"
    # A locator may refer to a cross-page signal. Only an explicit leading page, or
    # a single unambiguous page label, is used to detect mismatched references.
    pages = re.findall(r"(?:\bpage\s+(\d+)\b|第\s*(\d+)\s*页)", locator, re.IGNORECASE)
    if len(pages) == 1 and int(pages[0][0] or pages[0][1]) != item["page"]:
        if item["asset_sha256"] in split_pages:
            return "sheet_number_in_locator"
        return "locator_page_mismatch"
    return None


def pin_target(raw: Any) -> tuple[str, str | None, str | None]:
    """Connection, net, endpoint. Assembly never implies an open pin."""
    text = str(raw).strip()
    if text.upper() in {"NC", "N.C.", "NO CONNECT", "UNCONNECTED", "无连接", "未连接"}:
        return "no_connect", None, None
    if text.upper() in {"DNP", "DNI", "?", "UNKNOWN", "NONE", "N/A", "TBD", "-", ""}:
        return "unknown", None, None
    if re.fullmatch(r"[A-Z]{1,6}\d+\.(?:[A-Za-z_#][A-Za-z0-9_#~-]*|\d+)", text):
        return "endpoint", None, text
    if NET.fullmatch(text) and re.search(r"[A-Za-z]", text):
        return "net", text, None
    return "literal", None, None


def _net_id(value: str) -> str:
    return re.sub(r"^GPIO(\d+)$", r"G\1", value.strip().upper())


def _model(value: str) -> str:
    value = re.sub(r"[\s_-]", "", value).upper()
    return re.sub(r"^(\d+)R$", r"\1Ω", value)


def _routed_pins(fact: dict, ref: str | None):
    """Audit-only corroboration. Never promote left/right sequences or prose to structured pin facts."""
    attrs = fact["attributes"]
    for raw in attrs.values():
        match = re.search(r"(?:^|->|→)\s*([\w.+-]+)\s*(?:->|→)\s*([A-Z]{1,6}\d+)\s+pin\s*(\d+)$", str(raw))
        if match:
            yield match[2], int(match[3]), match[1]
    if not ref or not {"left", "right"} <= attrs.keys():
        return
    runs = re.findall(r"pins\s*(\d+)\s*[-–]\s*(\d+)", fact["statement"], re.IGNORECASE)
    if len(runs) != 2:
        return
    for key, (start, end) in zip(("left", "right"), runs):
        values = str(attrs[key]).split(",")
        if len(values) == int(end) - int(start) + 1 and all(NET.fullmatch(t.strip()) for t in values):
            for n, value in enumerate(values, int(start)):
                yield ref, n, value.strip()


# These conditions affect the claim. Other findings are routed to a human without
# changing its original confidence, e.g. a selected subset of an IC's pins.
HOLD = {
    "missing_locator",
    "locator_page_mismatch",
    "contradictory_pin",
    "invalid_pin_number",
    "pin_exceeds_count",
    "invalid_pin_range",
    "pin_range_order",
    "pin_range_length",
    "part_number_conflict",
    "pin_net_conflict",
    "pin_name_conflict",
    "assembly_conflict",
    "unit_scale",
    "assembly_as_pin",
    "scope_changed",
    "approval_expired",
    "invalid_pin_count",
    "duplicate_pin_fact",
    "part_number_held",
}


def findings(data: dict) -> dict[str, list[str]]:
    issues = defaultdict(set)
    components = defaultdict(list)
    signals = defaultdict(lambda: defaultdict(set))
    pin_owners = defaultdict(set)
    split_pages = {
        a["sha256"]
        for a in data["schematic_assets"]
        if a["pages"] == [1] and len(data["schematic_assets"]) > 1
    }
    for c in data["components"]:
        ref = c["reference"]
        q = quantity(c["part_number"])
        if q.get("unit") == "H" and abs(Decimal(q["value"])) >= 1:
            issues["component:" + ref].add("unit_scale")
        for ev in c["evidence"]:
            if reason := location_issue(ev, split_pages):
                issues["component:" + ref].add(reason)
            if REF.fullmatch(ref) and c["part_number"]:
                components[ev["asset_sha256"], ev["page"], ref].append(c["part_number"])
    for (_, _, ref), models in components.items():
        if len(set(map(_model, models))) > 1:
            issues["component:" + ref].add("part_number_conflict")

    for fact in data["facts"]:
        fid, attrs, ref = fact["id"], fact["attributes"], single_reference(fact)
        for ev in fact["evidence"]:
            if reason := location_issue(ev, split_pages):
                issues[fid].add(reason)
        if fact["confidence"] != "confirmed":
            continue
        pins, names, problems = pin_fields(attrs)
        if problems:
            issues[fid].update(problems)
        if pins and not ref:
            issues[fid].add("ambiguous_pin_reference")
        if any(str(raw).strip().upper() in {"DNP", "DNI"} for raw in pins.values()):
            issues[fid].add("assembly_as_pin")
        for key, raw in {**attrs, "statement": fact["statement"]}.items():
            q = quantity(raw)
            part = q.get("reference") or (
                ref if key in {"value", "inductance", "resistance", "capacitance"} else None
            )
            if part and q and re.fullmatch("[RCL][0-9]+", part):
                expected = {"R": "Ω", "C": "F", "L": "H"}[part[0]]
                if q["unit"] in {"Ω", "F", "H"} and q["unit"] != expected:
                    issues[fid].add("unit_dimension")
            if q and q["unit"] in {"H", "F"} and abs(Decimal(q["value"])) >= 1:
                if q["unit"] == "H" or key == "inductor":
                    issues[fid].add("unit_scale")
                else:
                    issues[fid].add("check_supercapacitor")
            if re.search(r"(?<![A-Za-z0-9.])(?:[1-9]\d*(?:\.\d+)?)\s*H(?![A-Za-z0-9])", str(raw)) and (
                key in {"inductor", "inductance"} or re.search(r"\bL\d+\b|电感", str(raw))
            ):
                issues[fid].add("unit_scale")
        # Without a single page the drawing cannot be assigned safely.
        if len(fact["evidence"]) != 1:
            continue
        ev = fact["evidence"][0]
        page_key = ev["asset_sha256"], ev["page"]
        if ref:
            scopes = components[(*page_key, ref)]
            if len(scopes) == 1:
                part = scopes[0]
                marked = re.search(
                    rf"(?<![A-Za-z0-9]){re.escape(ref)}\s*(?:is marked\s+|标为\s*|型号为\s*)([A-Za-z0-9_.-]+)",
                    fact["statement"],
                    re.IGNORECASE,
                )
                for value in (attrs.get("part_number"), marked and marked[1]):
                    if not value or _model(part) == _model(str(value)):
                        continue
                    model, claimed = _model(part), _model(str(value))
                    if model in claimed or claimed in model or not (model.isalnum() and claimed.isalnum()):
                        issues[fid].add("model_alias")
                    else:
                        issues[fid].add("part_number_conflict")
                assembly = attrs.get("assembly") or attrs.get("population")
                if assembly_marker(part) and str(assembly).upper() in {
                    "POPULATED",
                    "FITTED",
                    "INSTALLED",
                    "实装",
                }:
                    issues[fid].add("assembly_conflict")
            for n, raw in pins.items():
                pin_owners[(*page_key, ref, n)].add(fid)
                connection, net, endpoint = pin_target(raw)
                if connection not in {"literal", "unknown"}:
                    signals[(*page_key, ref, n, "net")][_net_id(net or endpoint or "NC")].add(fid)
                if names.get(n):
                    signals[(*page_key, ref, n, "name")][str(names[n]).upper()].add(fid)
        for owner, number, raw in _routed_pins(fact, ref):
            signals[(*page_key, owner, number, "net")][_net_id(raw)].add(fid)

    for key, values in signals.items():
        if len(values) > 1:
            for owners in values.values():
                for fid in owners:
                    issues[fid].add(f"pin_{key[-1]}_conflict")
    for owners in pin_owners.values():
        if len(owners) > 1:
            for fid in owners:
                issues[fid].add("duplicate_pin_fact")
    return {owner: sorted(reasons) for owner, reasons in sorted(issues.items())}
