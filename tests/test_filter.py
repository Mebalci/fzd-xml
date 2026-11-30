from pathlib import Path
import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from http.server import ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from xml_core import build_filtered_tree, load_json, local_name, product_summary
from product_spreadsheet import products_from_xlsx, products_to_xlsx, validate_products
from admin_server import Handler


FIXTURE_RULES = [
    {"enabled": True, "source_id": "524954", "barcode": "3501170818305", "images": ["https://example.com/extra.jpg"]},
    {"enabled": True, "barcode": "3026981382338", "images": []},
    {"enabled": True, "barcode": "3026982134219", "images": []},
    {"enabled": True, "barcode": "3026982133809", "images": []},
    {"enabled": True, "barcode": "3501177418331", "images": []},
    {"enabled": True, "barcode": "3501179860060", "images": []},
]


class FilterTests(unittest.TestCase):
    def test_only_six_products_and_extra_images(self):
        source = (ROOT / "tests/fixture.xml").read_bytes()
        settings = load_json(ROOT / "config/settings.json")
        rules = FIXTURE_RULES
        tree, selected, missing = build_filtered_tree(source, rules, settings)
        products = [n for n in tree.getroot() if local_name(n.tag) == "URUN"]
        self.assertEqual(6, len(products))
        self.assertEqual([], missing)
        self.assertEqual(6, len(selected))
        codes = {p.findtext("CODE") for p in products}
        self.assertNotIn("ISTENMEYEN", codes)
        self.assertTrue(products[0].findtext("RESIM2"))

    def test_excel_round_trip_preserves_products_and_images(self):
        rules = load_json(ROOT / "config/products.json")
        workbook = products_to_xlsx(rules, 16)
        imported = products_from_xlsx(workbook, 16)
        self.assertEqual(rules, imported)
        self.assertTrue(any(product["images"] for product in imported))

    def test_duplicate_active_identifier_is_rejected(self):
        products = [
            {"enabled": True, "name": "A", "barcode": "123", "images": []},
            {"enabled": True, "name": "B", "barcode": "123", "images": []},
        ]
        with self.assertRaisesRegex(ValueError, "iki kez"):
            validate_products(products)

    def test_duplicate_producer_code_is_allowed_with_unique_barcodes(self):
        products = [
            {"enabled": True, "name": "Mavi", "barcode": "111", "producer_code": "6030", "images": []},
            {"enabled": True, "name": "Siyah", "barcode": "222", "producer_code": "6030", "images": []},
        ]
        self.assertEqual(2, len(validate_products(products)))

    def test_duplicate_producer_code_without_stronger_identifier_is_rejected(self):
        products = [
            {"enabled": True, "name": "Mavi", "barcode": "111", "producer_code": "6030", "images": []},
            {"enabled": True, "name": "Siyah", "producer_code": "6030", "images": []},
        ]
        with self.assertRaisesRegex(ValueError, "benzersiz barkod"):
            validate_products(products)

    def test_fallback_conflicts_and_shared_codes(self):
        source = b"""<Urunler>
            <Urun><ID>1</ID><BARCODE>111</BARCODE><CODE>A</CODE><PRODUCERCODE>6030</PRODUCERCODE></Urun>
            <Urun><ID>2</ID><BARCODE>222</BARCODE><CODE>B</CODE>
                <BIRIM_1_BARCODE>111</BIRIM_1_BARCODE><PRODUCERCODE>6030</PRODUCERCODE></Urun>
        </Urunler>"""
        cases = [
            ({"barcode": "old", "code": "A"}, "A", None),
            ({"barcode": "old", "code": "old", "source_id": "2"}, "B", None),
            ({"barcode": "111", "code": "B"}, "B", None),
            ({"barcode": "222", "code": "A"}, None, "conflicting_identifiers"),
            ({"producer_code": "6030"}, None, "ambiguous_match"),
            ({"barcode": "111"}, None, "ambiguous_match"),
            ({"barcode": "old", "producer_code": "6030"}, None, "not_found"),
        ]
        for rule, code, reason in cases:
            with self.subTest(rule=rule):
                _, selected, missing = build_filtered_tree(source, [rule], {})
                self.assertEqual([code] if code else [], [item["code"] for item in selected])
                self.assertEqual([reason] if reason else [], [item["reason"] for item in missing])
        _, selected, missing = build_filtered_tree(source, [{"code": "B"}, {"source_id": "2"}], {})
        self.assertEqual([], selected)
        self.assertEqual(["duplicate_match", "duplicate_match"], [item["reason"] for item in missing])

    def test_summary_prefers_primary_barcode(self):
        product = ET.fromstring("<Urun><BIRIM_1_BARCODE>111</BIRIM_1_BARCODE><BARCODE>222</BARCODE></Urun>")
        self.assertEqual("222", product_summary(product)["barcode"])

    def test_cli_publishes_partial_and_preserves_xml_for_zero_matches(self):
        with tempfile.TemporaryDirectory() as directory:
            rules = Path(directory) / "products.json"
            output = Path(directory) / "test-urunler.xml"
            status = Path(directory) / "status.json"
            command = [
                sys.executable, "-X", "utf8", "scripts/build_filtered_xml.py",
                "--source-file", "tests/fixture.xml", "--output", str(output),
                "--products-file", str(rules), "--status-output", str(status),
            ]
            absent = {"barcode": "absent"}
            rules.write_text(json.dumps([*FIXTURE_RULES, absent]), encoding="utf-8")
            built = subprocess.run(command, cwd=ROOT, capture_output=True)
            self.assertEqual(0, built.returncode, built.stderr)
            report = load_json(status)
            self.assertEqual(6, report["selected_product_count"])
            self.assertEqual("not_found", report["missing_products"][0]["reason"])
            published = output.read_bytes()
            self.assertNotIn(b"ISTENMEYEN", published)

            rules.write_text(json.dumps([absent]), encoding="utf-8")
            built = subprocess.run(command, cwd=ROOT, capture_output=True)
            self.assertNotEqual(0, built.returncode)
            self.assertEqual(published, output.read_bytes())
            report = load_json(status)
            self.assertFalse(report["ok"])
            self.assertEqual(1, report["missing_product_count"])

    def test_admin_excel_download_and_import_endpoints(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{server.server_port}"
        try:
            with urllib.request.urlopen(base_url + "/api/products.xlsx", timeout=5) as response:
                workbook = response.read()
                self.assertEqual(200, response.status)
                self.assertIn("spreadsheetml", response.headers["Content-Type"])
            request = urllib.request.Request(
                base_url + "/api/import-xlsx",
                data=workbook,
                method="POST",
                headers={"Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                payload = json.loads(response.read().decode("utf-8"))
                rules = load_json(ROOT / "config/products.json")
                self.assertEqual(len(rules), payload["count"])
                self.assertEqual(rules[0]["barcode"], payload["products"][0]["barcode"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
