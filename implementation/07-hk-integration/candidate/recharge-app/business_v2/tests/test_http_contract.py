from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from urllib.request import Request, urlopen


RECHARGE_APP_ROOT = Path(__file__).resolve().parents[2]
if str(RECHARGE_APP_ROOT) not in sys.path:
    sys.path.insert(0, str(RECHARGE_APP_ROOT))

from business_v2 import API_PREFIX, BusinessHttpApi, BusinessService, ROUTE_SPECS


JSON_HEADERS = {"Content-Type": "application/json; charset=utf-8"}
FAKE_CODES = (
    "ssPLUSFAKE00000000001",
    "ssPRO5XFAKE0000000002",
    "ssPRO20FAKE0000000003",
    "ssDISABLEFAKE00000004",
    "ssSPAREFAKE0000000005",
)


def _contains_key(value: object, key: str) -> bool:
    if isinstance(value, dict):
        return key in value or any(_contains_key(item, key) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_key(item, key) for item in value)
    return False


class BusinessHttpContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        database_path = Path(self._temporary_directory.name) / "business-v2.sqlite3"
        codes = iter(FAKE_CODES)
        self.service = BusinessService(database_path, code_factory=lambda: next(codes))
        self.service.initialize()
        self.api = BusinessHttpApi(self.service)

    def tearDown(self) -> None:
        self.service.close()
        self._temporary_directory.cleanup()

    def request(
        self,
        path: str,
        payload: object,
        *,
        method: str = "POST",
        authorized: bool = True,
        headers: dict[str, str] | None = None,
    ):
        return self.api.dispatch(
            method,
            path,
            headers or JSON_HEADERS,
            json.dumps(payload, separators=(",", ":")).encode("utf-8"),
            authorized=authorized,
        )

    def generate(self, category: str, count: int = 1):
        result = self.request(
            f"{API_PREFIX}/admin/cdks/generate",
            {"category": category, "count": count},
        )
        self.assertEqual(result.status_code, 200, result.payload)
        self.assertTrue(result.payload["ok"])
        return result

    def issue(self, category: str, store_order_ref: str):
        generated = self.generate(category)
        lock = self.request(
            f"{API_PREFIX}/store/lock",
            {
                "store_order_ref": store_order_ref,
                "category": category,
                "lock_deadline": time.time() + 3600,
                "idempotency_key": f"lock-{store_order_ref}",
            },
        )
        self.assertEqual(lock.status_code, 200, lock.payload)
        issued = self.request(
            f"{API_PREFIX}/store/issue",
            {
                "store_order_ref": store_order_ref,
                "idempotency_key": f"issue-{store_order_ref}",
            },
        )
        self.assertEqual(issued.status_code, 200, issued.payload)
        return generated, issued

    def test_authorization_and_public_health(self) -> None:
        health = self.api.dispatch(
            "GET",
            f"{API_PREFIX}/health",
            {},
            b"",
            authorized=False,
        )
        self.assertEqual(health.status_code, 200)
        self.assertFalse(health.payload["automatic_scheduling"])
        self.assertFalse(health.payload["execution_integration"])
        self.assertFalse(health.payload["legacy_worker_integration"])

        denied = self.request(
            f"{API_PREFIX}/admin/cdks/generate",
            {"category": "plus", "count": 1},
            authorized=False,
        )
        self.assertEqual(denied.status_code, 401)
        self.assertEqual(denied.payload["error_code"], "unauthorized")

    def test_strict_json_contract(self) -> None:
        wrong_type = self.api.dispatch(
            "POST",
            f"{API_PREFIX}/admin/cdks/inventory",
            {"Content-Type": "text/plain"},
            b"{}",
            authorized=True,
        )
        self.assertEqual(wrong_type.status_code, 415)

        duplicate = self.api.dispatch(
            "POST",
            f"{API_PREFIX}/admin/cdks/inventory",
            JSON_HEADERS,
            b'{"category":"plus","category":"pro_5x"}',
            authorized=True,
        )
        self.assertEqual(duplicate.status_code, 400)

        non_object = self.api.dispatch(
            "POST",
            f"{API_PREFIX}/admin/cdks/inventory",
            JSON_HEADERS,
            b"[]",
            authorized=True,
        )
        self.assertEqual(non_object.status_code, 400)

        extra = self.request(
            f"{API_PREFIX}/admin/cdks/plus/page",
            {"category": "plus"},
        )
        self.assertEqual(extra.status_code, 400)
        self.assertIn("unexpected fields", extra.payload["message"])

    def test_fixed_category_pages_all_page_and_inventory_are_code_free(self) -> None:
        for category in ("plus", "pro_5x", "pro_20x"):
            generated = self.generate(category)
            self.assertFalse(_contains_key(generated.payload, "code"))

        for category in ("plus", "pro_5x", "pro_20x"):
            page = self.request(
                f"{API_PREFIX}/admin/cdks/{category}/page",
                {},
            )
            self.assertEqual(page.status_code, 200, page.payload)
            self.assertEqual(page.payload["page"]["total"], 1)
            self.assertEqual(page.payload["page"]["items"][0]["category"], category)
            self.assertFalse(_contains_key(page.payload, "code"))

        all_page = self.request(f"{API_PREFIX}/admin/cdks/all/page", {})
        self.assertEqual(all_page.status_code, 200, all_page.payload)
        self.assertEqual(all_page.payload["page"]["total"], 3)
        self.assertFalse(_contains_key(all_page.payload, "code"))

        inventory = self.request(f"{API_PREFIX}/admin/cdks/inventory", {})
        self.assertEqual(inventory.status_code, 200, inventory.payload)
        self.assertEqual(
            [row["category"] for row in inventory.payload["inventory"]],
            ["plus", "pro_5x", "pro_20x"],
        )
        self.assertFalse(_contains_key(inventory.payload, "code"))

    def test_only_issue_returns_plaintext_and_submit_uses_authoritative_category(self) -> None:
        generated, issued = self.issue("pro_5x", "store-order-issue")
        self.assertFalse(_contains_key(generated.payload, "code"))
        self.assertEqual(issued.payload["issue"]["code"], FAKE_CODES[0])

        replay = self.request(
            f"{API_PREFIX}/store/issue",
            {
                "store_order_ref": "store-order-issue",
                "idempotency_key": "issue-store-order-issue",
            },
        )
        self.assertEqual(replay.status_code, 200, replay.payload)
        self.assertEqual(replay.payload["issue"]["code"], FAKE_CODES[0])

        rejected = self.request(
            f"{API_PREFIX}/processing/submit",
            {
                "raw_cdk": FAKE_CODES[0],
                "processing_order_ref": "processing-order-1",
                "idempotency_key": "submit-processing-order-1",
                "expected_category": "plus",
            },
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("unexpected fields", rejected.payload["message"])

        submitted = self.request(
            f"{API_PREFIX}/processing/submit",
            {
                "raw_cdk": f"  {FAKE_CODES[0]}\t",
                "processing_order_ref": "processing-order-1",
                "idempotency_key": "submit-processing-order-1",
            },
        )
        self.assertEqual(submitted.status_code, 200, submitted.payload)
        self.assertEqual(submitted.payload["submission"]["category"], "pro_5x")
        self.assertEqual(submitted.payload["submission"]["saga_state"], "complete")
        self.assertFalse(_contains_key(submitted.payload, "code"))

        redeemed = self.request(
            f"{API_PREFIX}/processing/redeem",
            {
                "processing_order_ref": "processing-order-1",
                "success_fact_ref": "synthetic-success-fact-1",
                "idempotency_key": "redeem-processing-order-1",
            },
        )
        self.assertEqual(redeemed.status_code, 200, redeemed.payload)
        self.assertEqual(redeemed.payload["redemption"]["status"], "redeemed")
        self.assertEqual(redeemed.payload["redemption"]["category"], "pro_5x")
        self.assertFalse(_contains_key(redeemed.payload, "code"))

    def test_disable_response_is_code_free(self) -> None:
        generated = self.generate("plus")
        cdk_id = generated.payload["batch"]["cdk_ids"][0]
        disabled = self.request(
            f"{API_PREFIX}/admin/cdks/disable",
            {
                "cdk_id": cdk_id,
                "reason": "synthetic-compromised-code",
                "idempotency_key": "disable-synthetic-1",
            },
        )
        self.assertEqual(disabled.status_code, 200, disabled.payload)
        self.assertEqual(disabled.payload["cdk"]["status"], "disabled")
        self.assertFalse(_contains_key(disabled.payload, "code"))

    def test_no_execution_or_worker_routes_exist(self) -> None:
        forbidden_parts = (
            "dispatch",
            "schedule",
            "claim",
            "supersede",
            "result",
            "worker",
            "requeue",
        )
        registered_paths = tuple(path for _method, path, _protected in ROUTE_SPECS)
        for path in registered_paths:
            self.assertFalse(
                any(part in path.lower() for part in forbidden_parts),
                path,
            )

        for suffix in (
            "/queue/dispatch",
            "/queue/schedule",
            "/queue/claim",
            "/queue/supersede",
            "/queue/result",
            "/queue/requeue",
            "/resource/supersede",
            "/processing/result",
            "/worker/next",
        ):
            result = self.request(f"{API_PREFIX}{suffix}", {})
            self.assertEqual(result.status_code, 404, suffix)

    def test_standard_library_loopback_http_transport(self) -> None:
        api = self.api

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                result = api.dispatch(
                    self.command,
                    self.path,
                    dict(self.headers),
                    body,
                    authorized=self.headers.get("X-Synthetic-Auth") == "allow",
                )
                encoded = json.dumps(result.payload).encode("utf-8")
                self.send_response(result.status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, _format: str, *args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            request = Request(
                f"http://127.0.0.1:{server.server_port}"
                f"{API_PREFIX}/admin/cdks/inventory",
                data=b"{}",
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Synthetic-Auth": "allow",
                },
            )
            with urlopen(request, timeout=5) as response:
                payload = json.loads(response.read().decode("utf-8"))
            self.assertEqual(response.status, 200)
            self.assertEqual(
                [row["category"] for row in payload["inventory"]],
                ["plus", "pro_5x", "pro_20x"],
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
