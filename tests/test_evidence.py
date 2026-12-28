from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pymupdf

from scripts import fetch_schematics
from scripts.build_evidence import build
from scripts.build_product_manifest import build_inventory, extract_schematic_urls
from scripts.pipeline_common import (
    PROJECT_ROOT,
    canonical_json_bytes,
    load_json,
    sha256_bytes,
)
from scripts.semantic_checks import (
    findings,
    pin_fields,
    pin_target,
    quantity,
    single_reference,
)
from scripts.validate_description import validate_description_data
from tests.test_description_pipeline import fixture_data


class ValidationTests(unittest.TestCase):
    def test_manifest_owner_aggregate_statement_and_locator(self):
        schema = load_json(PROJECT_ROOT / "schemas" / "schematic-description.schema.json")
        for change in (
            "product_id",
            "product_input_sha256",
            "assets_sha256",
            "locator",
            "statement",
            "part_number",
            "empty_locator",
            "page_sha",
            "source",
        ):
            with self.subTest(change=change):
                product, manifest, data = fixture_data()
                fact = data["facts"][0]
                if change in {"product_id", "product_input_sha256", "assets_sha256"}:
                    manifest[change] = "f" * 64
                elif change == "statement":
                    fact["statement"] = "U1 is marked XYZ789 and connects to NET_A."
                elif change == "part_number":
                    fact["attributes"]["part_number"] = "XYZ789"
                elif change == "page_sha":
                    manifest["assets"][0]["pages"][0]["sha256"] = "f" * 64
                    manifest["assets_sha256"] = sha256_bytes(canonical_json_bytes(manifest["assets"]))
                elif change == "source":
                    product["schematics"] = [
                        {"ordinal": 0, "kind": "image", "url": "https://example.test/b.png"}
                    ]
                else:
                    fact["evidence"][0]["locator"] = (
                        " " if change == "empty_locator" else "J88 on non-existent page 4"
                    )
                self.assertTrue(
                    validate_description_data(data, schema=schema, product=product, asset_manifest=manifest)
                )

    def test_pin_aliases_count_and_non_connections(self):
        pins, names, errors = pin_fields({"pin_1": "SYS_P050", "pin1": "SYS_P050", "pin1_name": "EN"})
        self.assertEqual(pins, {1: "SYS_P050"})
        self.assertEqual(names, {1: "EN"})
        self.assertEqual(errors, ["duplicate_pin"])
        for attrs, expected in [
            ({"pin_1": "X", "pin01": "Y"}, "contradictory_pin"),
            ({"pin_count": 4, "pin5": "5V"}, "pin_exceeds_count"),
            ({"pin_count": -1}, "invalid_pin_count"),
            ({"pins1_3": "A,B"}, "pin_range_length"),
            ({"pins1_3": "1:A,3:B,2:C"}, "pin_range_order"),
            ({"pins1_2": "SCL/SDA"}, "unresolved_pin_range"),
            ({"pins1_2": "SCL,SDA"}, "unresolved_pin_range"),
            ({"pins1_99": "NC"}, "unresolved_pin_range"),
        ]:
            self.assertIn(expected, pin_fields(attrs)[2])
        self.assertEqual(pin_target("DNP"), ("unknown", None, None))
        self.assertEqual(pin_target("NC"), ("no_connect", None, None))
        self.assertEqual(pin_target("U2.VOUT"), ("endpoint", None, "U2.VOUT"))
        self.assertEqual(pin_target("GND"), ("net", "GND", None))
        self.assertNotEqual(pin_target("TTL3.3V")[0], "endpoint")
        for subject in ["J1/J2 pins", "J1 / J2", "RAK3172 pins", "I2C port", "STM32 PWM"]:
            self.assertIsNone(single_reference({"subject": subject, "attributes": {}}))

    def test_unit_case_and_rf_exception(self):
        for raw in ["2.2uH", "2.2UH", "2.2μH", "2.2 µH"]:
            self.assertEqual(quantity(raw)["value"], "0.0000022")
        self.assertEqual(quantity("10mΩ")["value"], "0.010")
        self.assertEqual(quantity("10MΩ")["value"], "10000000")
        self.assertEqual(quantity("SYS_P050"), {})
        self.assertEqual(quantity("3.3–5 V"), {})
        _, _, data = fixture_data()
        row = data["facts"][0]
        row["attributes"].update(inductor="L1 2.20H", series="R1 2.4nH")
        self.assertEqual(findings(data)[row["id"]], ["unit_dimension", "unit_scale"])

    def test_compound_quantities_keep_secondary_ratings_separate(self):
        for text in ["22 µF / 16 V", "22uF/16V"]:
            q = quantity(text)
            self.assertEqual((q["value"], q["unit"]), ("0.000022", "F"))
            (rating,) = q["ratings"]
            self.assertEqual((rating["value"], rating["unit"]), ("16", "V"))
        q = quantity("L1 6.8uH/3012")
        self.assertEqual(
            (q["reference"], q["value"], q["unit"], q["package"]), ("L1", "0.0000068", "H", "3012")
        )
        for ambiguous in ["5V/2A", "22uF/100nF", "6.8uH/DSS34", "C1/C2 22uF/16V", "1uF/3V/4V"]:
            self.assertEqual(quantity(ambiguous), {})

    def test_routed_pins_and_per_sheet_isolation(self):
        _, _, data = fixture_data()
        row = data["facts"][0]
        row.update(
            subject="M1 模块",
            attributes={"left": "GND,VIN", "right": "GPIO42,RX"},
            statement="M1 pins1-2 左，pins3-4 右",
        )
        route = copy.deepcopy(row)
        route.update(id="debug.uart", attributes={"rx": "U0RXD -> RX -> M1 pin3"})
        data["facts"].append(route)
        self.assertEqual(set(findings(data)), {"component.u1", "debug.uart"})
        route["evidence"][0]["page"] = 2
        self.assertEqual(findings(data), {})

    def test_duplicate_pin_claim_detected_even_with_friendly_heading(self):
        _, _, data = fixture_data()
        row = data["facts"][0]
        row.update(
            subject="LCD SPI",
            statement="J3 pins1-2 are VOUT and ground.",
            attributes={"pin1": "backlight VOUT", "pin2": "GND"},
        )
        data["facts"].append(dict(row, id="pin.j3", attributes={"reference": "J3", "pin1": "U2.VOUT"}))
        self.assertEqual(findings(data)["pin.j3"], ["duplicate_pin_fact"])

    def test_inventory_preserves_pdf_images_and_sku_scope(self):
        body = """# Demo
<span class="product-sku">SKU:P001/P001-V1B</span>
## 介绍
不兼容 SKU:K002。
## 原理图
<img src="https://example.test/@akita.webp" width="5%">
- [Base PDF](https://example.test/Base_v1.1.pdf)
<img src="https://example.test/MainBoard.webp">
<img src="https://example.test/%40author.jpg?x=y">
"""
        self.assertEqual([r["kind"] for r in extract_schematic_urls(body)], ["image"])
        self.assertEqual(extract_schematic_urls(body.replace("MainBoard", "@guest"))[0]["kind"], "pdf")
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "page.md"
            path.write_text(body, encoding="utf-8")
            inv = build_inventory(path.parent)
            self.assertEqual(inv["summary"], {"products": 1, "mixed": 1, "pdf": 1, "image": 1})
            self.assertEqual(inv["products"][0]["sku_candidates"], ["P001", "P001-V1B"])
            self.assertEqual(inv["products"][0]["candidates"][0]["version_hint"], "v1.1")
            self.assertEqual(path.read_text(encoding="utf-8"), body)


class OfflineBuildTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.facts, self.objects = self.root / "input", self.root / "objects"
        self.facts.mkdir()
        self.objects.mkdir()
        _, _, self.doc = fixture_data()
        self.pid = self.doc["product"]["product_id"]
        self.fact = self.doc["facts"][0]
        self.fact["attributes"] = {
            "reference": "U1",
            "pin_1": "SYS_P050",
            "pin1_name": "EN",
            "pin2": "NC",
            "pin3": "U2.VOUT",
            "assembly": "NC",
            "pins4_5": "4:GND,5:SCL",
            "inductor": "L1 2.2UH",
        }
        self.data = b"RIFF\x00\x00\x00\x00WEBPdata"
        self.sha = sha256_bytes(self.data)
        self.doc["schematic_assets"][0]["sha256"] = self.sha
        self.fact["evidence"][0]["asset_sha256"] = self.sha
        (self.objects / self.sha).write_bytes(self.data)
        self.scope = {
            "skus": ["P001-V1B"],
            "hardware_version": "V1B",
            "protocols": {"i2c.md": "d" * 64},
            "assets": {self.sha: {"role": "main", "version": "V1B", "pages": [1]}},
            "approved": ["component.u1"],
            "regions": [{"id": "component.u1", "sha256": self.sha, "page": 1, "region": [0.2, 0, 0.6, 1]}],
        }
        self.path = self.facts / f"{self.pid}.json"
        self.write()

    def write(self):
        self.path.write_bytes(canonical_json_bytes(self.doc))

    def snapshot(self, name="out", previous=None):
        return build(
            self.facts,
            self.root / name,
            bindings={self.pid: self.scope},
            objects=[self.objects],
            previous=self.root / previous if previous else None,
        )

    def rows(self, name="out", *, search=True):
        stream = "search.jsonl" if search else "relations.jsonl"
        return list(map(json.loads, (self.root / name / stream).read_bytes().splitlines()))

    def test_machine_and_human_views(self):
        self.snapshot()
        pins = {r["pin"]: r for r in self.rows() if r["kind"] == "pin"}
        self.assertEqual(len(pins), 5)
        self.assertEqual((pins[1]["pin_name"], pins[1]["net"]), ("EN", "SYS_P050"))
        self.assertEqual((pins[2]["connection"], pins[2]["net"]), ("no_connect", None))
        self.assertEqual((pins[3]["connection"], pins[3]["endpoint"]), ("endpoint", "U2.VOUT"))
        self.assertTrue(all(row["assembly"] == "NC" for row in pins.values()))
        for row in pins.values():
            self.assertEqual(row["review_status"], "reviewed")
            self.assertEqual(row["evidence"][0]["regions"], [[0.2, 0, 0.6, 1]])
        q = next(r for r in self.rows() if r["kind"] == "quantity")
        self.assertEqual((q["reference"], q["unit"], q["assembly"]), ("L1", "H", None))
        md = (self.root / "out/generated_docs/Demo.md").read_text(encoding="utf-8")
        self.assertIn("## 参数与信号索引", md)
        self.assertIn("- 参数与网络：", md)
        for pair in ["reference=U1", "pin1=SYS_P050", "pin3=U2.VOUT", "pin4=GND", "pins4_5=4:GND,5:SCL"]:
            self.assertIn(f"{pair}", md)
        self.assertNotIn("pin_1=", md)
        self.assertEqual(self.path.read_bytes(), (self.root / "out/original" / self.path.name).read_bytes())

    def test_same_page_conflict_holds_only_affected_rows(self):
        conflict = copy.deepcopy(self.fact)
        conflict["id"] = "pin.alt"
        conflict["attributes"] = {"reference": "U1", "pin1": "GPIO42"}
        other = copy.deepcopy(self.fact)
        other.update(id="pin.ok", subject="U3", attributes={"reference": "U3", "pin1": "GND"})
        self.doc["facts"].extend([conflict, other])
        self.write()
        result = self.snapshot()
        self.assertEqual(result["summary"]["held"], 2)
        self.assertEqual({r["fact_id"] for r in self.rows()}, {"component:U1", "pin.ok"})
        md = (self.root / "out/generated_docs/Demo.md").read_text(encoding="utf-8")
        self.assertNotIn("GPIO42", md.split("## 待确认事项")[0])
        self.assertIn("GPIO42", md.split("## 待确认事项")[1])

    def test_label_only_and_component_scale(self):
        self.fact["attributes"]["pin6_name"] = "ANT"
        self.doc["components"].append(dict(self.doc["components"][0], reference="L1", part_number="2.20H"))
        self.doc["keywords"].append("L1 2.20H")
        self.write()
        self.assertEqual(self.snapshot()["summary"]["held"], 1)
        self.assertFalse(any(r["kind"] == "component" and r["reference"] == "L1" for r in self.rows()))
        row = next(r for r in self.rows() if r["pin"] == 6)
        self.assertEqual((row["pin_name"], row["net"], row["connection"]), ("ANT", None, "unknown"))
        md = (self.root / "out/generated_docs/Demo.md").read_text(encoding="utf-8")
        self.assertIn("pin6_name=ANT", md)
        self.assertNotIn("pin6=ANT", md)
        self.assertNotIn("2.20H", md)

    def test_manual_hold_targets_only_matching_cell_and_refuses_stale_value(self):
        part = self.doc["components"][0]
        self.scope["hold"] = [
            {
                "product": "Demo",
                "ref": "U1",
                "old": part["part_number"],
                "new": "ABC12Z",
                "sha256": self.sha,
                "page": 1,
                "region": [0.1, 0.2, 0.2, 0.3],
                "note": "Last digit unclear",
            }
        ]
        self.fact["statement"] = "U1 connects to NET_A."
        self.write()
        self.assertEqual(self.snapshot()["summary"]["held"], 1)
        output = load_json(self.root / "out/artifacts/facts" / self.path.name)
        self.assertEqual(output["components"][0], {**part, "part_number": None})
        self.assertEqual(output["facts"][0]["confidence"], "confirmed")
        self.assertFalse(any(r["kind"] == "component" for r in self.rows()))
        md = (self.root / "out/generated_docs/Demo.md").read_text(encoding="utf-8")
        main, pending = md.split("## 待确认事项")
        self.assertIn("| U1 | 未标注 | Controller |", main)
        for model in (part["part_number"], "ABC12Z"):
            self.assertNotIn(model, main)
            self.assertIn(model, pending)
        self.scope["hold"][0]["old"] = "ABC124"
        with self.assertRaisesRegex(ValueError, "ambiguous part-number"):
            self.snapshot("mismatch")

    def test_no_implicit_upgrade_from_approval(self):
        self.fact["confidence"] = "uncertain"
        self.doc["needs_review"].append(
            {
                "id": "check",
                "fact_id": self.fact["id"],
                "reason": "unclear",
                "question": "read labels",
                "evidence": self.fact["evidence"],
            }
        )
        self.write()
        self.snapshot()
        self.assertEqual({r["kind"] for r in self.rows()}, {"component"})
        self.assertIn("uncertain", {r["review_status"] for r in self.rows(search=False)})

    def test_prior_invalidates_changed_review_until_new_review(self):
        first = self.snapshot()
        second = self.snapshot("same", "out")
        self.assertEqual(first["files"], second["files"])
        self.assertEqual(second["summary"]["actions"], {"unchanged": 1})
        self.scope["protocols"]["i2c.md"] = "b" * 64
        revision = self.snapshot("changed", "same")
        self.assertIn("protocols", revision["products"][self.pid]["changed"])
        self.assertEqual(revision["summary"]["held"], 1)
        self.assertEqual(self.snapshot("still-held", "changed")["summary"]["held"], 1)
        self.scope["review_rev"] = "second-look"
        self.assertEqual(self.snapshot("reviewed", "changed")["summary"]["held"], 0)
        self.fact["attributes"]["pin3"] = "CHANGED"
        self.write()
        self.assertEqual(self.snapshot("stale", "reviewed")["summary"]["held"], 1)

    def test_same_sha_does_not_transfer_review_or_sku(self):
        other = copy.deepcopy(self.doc)
        other["product"].update(product_id="another-product", sku="P002")
        other["components"][0]["part_number"] = "XYZ789"
        (self.facts / "another-product.json").write_bytes(canonical_json_bytes(other))
        summary = self.snapshot()["summary"]
        self.assertEqual(summary["drawings"], 1)
        self.assertEqual(summary["shared_differences"], 1)
        self.assertEqual(len(list((self.root / "out/generated_docs").glob("Demo--*.md"))), 2)
        rows = [r for r in self.rows() if r["product_id"] == "another-product"]
        self.assertTrue(rows)
        self.assertTrue(all(r["skus"] == ["P002"] and r["review_status"] != "reviewed" for r in rows))

    def test_narrow_drawing_sku_never_expands_to_all_product_variants(self):
        self.scope["skus"] = ["P001", "P001-V1B"]
        self.scope["assets"][self.sha]["skus"] = ["P001-V1B"]
        self.snapshot()
        self.assertTrue(all(r["skus"] == ["P001-V1B"] for r in self.rows()))
        self.scope["assets"][self.sha]["skus"] = ["P001-V2"]
        with self.assertRaisesRegex(ValueError, "incompatible asset SKU"):
            self.snapshot("bad-sku")

    def test_missing_object_held_out_of_search_and_corruption_rejected(self):
        path = self.objects / self.sha
        path.unlink()
        self.snapshot()
        self.assertFalse(self.rows())
        self.assertTrue(self.rows(search=False))
        path.write_bytes(b"wrong bytes")
        with self.assertRaisesRegex(ValueError, "Corrupt drawing"):
            self.snapshot("corrupt")

    def test_wrong_binding_and_regions_rejected(self):
        self.scope["regions"][0]["region"] = [0.8, 0, 0.5, 1]
        with self.assertRaisesRegex(ValueError, "invalid region"):
            self.snapshot()
        self.scope["regions"][0]["region"] = [0, 0, 0.5, 1]
        self.scope["assets"][self.sha]["pages"] = [2]
        with self.assertRaisesRegex(ValueError, "nonexistent page"):
            self.snapshot("page")
        self.scope["assets"] = {}
        self.snapshot("unbound")
        self.assertFalse(self.rows("unbound"))

    def test_reuses_one_verified_pdf_and_preserves_original_assets(self):
        with pymupdf.open() as doc:
            page = doc.new_page()
            page.insert_text((30, 50), "U2 REGULATOR")
            page.set_rotation(90)
            doc.new_page()
            pdf = doc.tobytes()
        digest = sha256_bytes(pdf)
        (self.objects / "alternate.pdf").write_bytes(pdf)
        self.scope["assets"][digest] = {"role": "pdf", "pages": [1, 2]}
        self.snapshot()
        drawing = load_json(self.root / "out/drawings" / f"{digest}.json")
        self.assertEqual(len(drawing["pages"]), 2)
        text, x, y, w, h = drawing["pages"][0]["words"][0]
        self.assertEqual(text, "U2")
        self.assertTrue(0 <= x < x + w <= 1 and 0 <= y < y + h <= 1)
        with patch(
            "scripts.build_evidence.inspect_drawing", side_effect=AssertionError("unexpected PDF read")
        ):
            self.snapshot("next", "out")
        self.assertEqual(
            load_json(self.root / "out/artifacts/facts" / self.path.name)["schematic_assets"],
            self.doc["schematic_assets"],
        )

    def test_cached_original_retained_without_network(self):
        product = {
            **self.doc["product"],
            "schematics": [
                {"url": self.doc["schematic_assets"][0]["source_url"], "kind": "image", "ordinal": 0}
            ],
        }
        args = {
            "assets_root": self.root / "assets",
            "session": Mock(),
            "timeout": 10,
            "max_bytes": 1024,
            "dpi": 72,
            "object_store": self.root / "cache",
        }
        with (
            patch.object(fetch_schematics, "PROJECT_ROOT", self.root),
            patch.object(fetch_schematics, "download_bytes", return_value=(self.data, "image/webp")) as fake,
        ):
            first, _ = fetch_schematics.fetch_product(product, **args)
            source = self.root / first["assets"][0]["source_path"]
            source.unlink()
            again, _ = fetch_schematics.fetch_product(product, **args, offline=True)
            self.assertEqual(first, again)
            product["input_sha256"] = "d" * 64
            with self.assertRaisesRegex(ValueError, "No verified local drawing"):
                fetch_schematics.fetch_product(product, **args, offline=True)
            self.assertEqual(fake.call_count, 1)
            fake.return_value = self.data + b"v2", "image/webp"
            fetch_schematics.fetch_product(product, **args, reuse_verified=True)
            self.assertEqual((args["object_store"] / self.sha).read_bytes(), self.data)
            self.assertEqual(len(list(args["object_store"].iterdir())), 2)
