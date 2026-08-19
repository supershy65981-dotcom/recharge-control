from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from wsgiref.simple_server import make_server


RELEASE_ROOT = (
    Path(__file__).resolve().parents[2]
    / "09-release"
    / "acceptance"
    / "minimal-release"
)
APP_ROOT = RELEASE_ROOT / "recharge-app"
CONTROL_ROOT = RELEASE_ROOT / "recharge-control"
sys.path[:0] = [str(APP_ROOT), str(CONTROL_ROOT)]

from minimal_card_pool import MinimalCardPool
from minimal_cdk_domain import MinimalCdkDomain
from minimal_order_queue import MinimalOrderQueue
from recharge_app_minimal_route import mount_minimal_routes as mount_app
from recharge_control_minimal_route import mount_minimal_routes as mount_control


def _fallback(environ, start_response):
    body = b"fallback"
    start_response(
        "418 I'm a teapot",
        [("Content-Type", "text/plain"), ("Content-Length", str(len(body)))],
    )
    return [body]


class _LoopbackServer:
    def __init__(self, application) -> None:
        self._server = make_server("127.0.0.1", 0, application)
        self.port = int(self._server.server_port)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_args):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)

    def request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        content_type: str | None = None,
        authorized: bool = True,
    ) -> tuple[int, dict[str, str], bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        headers: dict[str, str] = {}
        if authorized:
            headers["X-Minimal-Auth"] = "accepted"
        if content_type is not None:
            headers["Content-Type"] = content_type
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        result = (
            response.status,
            {name.lower(): value for name, value in response.getheaders()},
            response.read(),
        )
        connection.close()
        return result


class SingleLayerMinimalRoutesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        root = Path(self._temporary.name)
        self.cdk_db = root / "minimal-cdk.sqlite3"
        self.order_db = root / "minimal-orders.sqlite3"
        self.card_db = root / "minimal-cards.sqlite3"

        with MinimalCdkDomain(self.cdk_db) as domain:
            domain.initialize()
            domain.generate_codes(
                "plus",
                1,
                code_factory=lambda: "Synthetic-Plus-001",
            )
        queue = MinimalOrderQueue(self.order_db)
        queue.migrate()
        queue.create_order("synthetic-order-001", "plus")
        with MinimalCardPool.open(self.card_db) as domain:
            domain.register_card(
                "synthetic-plus-001",
                pool_name="plus",
                balance_minor=500,
            )

        self.authorize = (
            lambda environ: environ.get("HTTP_X_MINIMAL_AUTH") == "accepted"
        )

    def tearDown(self) -> None:
        self._temporary.cleanup()

    @staticmethod
    def _json(value: object) -> bytes:
        return json.dumps(value, separators=(",", ":")).encode("utf-8")

    def test_recharge_app_loopback_routes_are_authenticated_and_minimal(self):
        application = mount_app(
            _fallback,
            cdk_db_path=self.cdk_db,
            order_db_path=self.order_db,
            authorize=self.authorize,
        )
        with _LoopbackServer(application) as server:
            status, _, _ = server.request(
                "GET", "/minimal/cdk/inventory", authorized=False
            )
            self.assertEqual(403, status)

            status, _, body = server.request("GET", "/minimal/cdk/inventory")
            self.assertEqual(200, status)
            inventory = json.loads(body)["inventory"]
            self.assertEqual(["plus", "pro_5x", "pro_20x"], [row["category"] for row in inventory])
            self.assertEqual(1, inventory[0]["available"])

            status, _, body = server.request("GET", "/minimal/orders/public")
            self.assertEqual(200, status)
            created = json.loads(body)["orders"][0]
            original_sequence = created["dispatch_seq"]

            status, _, body = server.request(
                "POST",
                "/minimal/orders/status",
                body=self._json(
                    {
                        "processing_order_ref": "synthetic-order-001",
                        "target_status": "waiting_resource",
                        "expected_status": "queued",
                    }
                ),
                content_type="application/json",
            )
            self.assertEqual(200, status)
            waiting = json.loads(body)
            self.assertEqual("waiting_resource", waiting["status"])
            self.assertEqual(original_sequence, waiting["dispatch_seq"])

            status, _, body = server.request("GET", "/minimal/orders/public")
            self.assertEqual(200, status)
            self.assertEqual(
                "synthetic-order-001",
                json.loads(body)["orders"][0]["processing_order_ref"],
            )

            status, _, _ = server.request("POST", "/minimal/execute")
            self.assertEqual(404, status)
            status, _, body = server.request("GET", "/health")
            self.assertEqual(418, status)
            self.assertEqual(b"fallback", body)

    def test_recharge_control_loopback_routes_expose_only_local_console(self):
        application = mount_control(
            _fallback,
            database_path=self.card_db,
            authorize=self.authorize,
        )
        with _LoopbackServer(application) as server:
            status, _, _ = server.request(
                "GET", "/console/plus", authorized=False
            )
            self.assertEqual(403, status)

            status, headers, body = server.request("GET", "/console/plus")
            self.assertEqual(200, status)
            self.assertIn("text/html", headers["content-type"])
            self.assertIn(b"synthetic-plus-001", body)

            status, headers, _ = server.request(
                "POST",
                "/console/pools/plus/minimum-balance",
                body=b"minimum_balance_minor=600",
                content_type="application/x-www-form-urlencoded",
            )
            self.assertEqual(303, status)
            self.assertEqual("/console/plus", headers["location"])

            status, _, _ = server.request("GET", "/console/select-card")
            self.assertEqual(404, status)
            status, _, body = server.request("GET", "/health")
            self.assertEqual(418, status)
            self.assertEqual(b"fallback", body)

    def test_missing_databases_fail_closed_without_creation(self):
        missing_app = Path(self._temporary.name) / "missing-app.sqlite3"
        missing_orders = Path(self._temporary.name) / "missing-orders.sqlite3"
        app = mount_app(
            _fallback,
            cdk_db_path=missing_app,
            order_db_path=missing_orders,
            authorize=self.authorize,
        )
        with _LoopbackServer(app) as server:
            status, _, _ = server.request("GET", "/minimal/cdk/inventory")
            self.assertEqual(503, status)
        self.assertFalse(missing_app.exists())
        self.assertFalse(missing_orders.exists())

        missing_cards = Path(self._temporary.name) / "missing-cards.sqlite3"
        control = mount_control(
            _fallback,
            database_path=missing_cards,
            authorize=self.authorize,
        )
        with _LoopbackServer(control) as server:
            status, _, _ = server.request("GET", "/console/public")
            self.assertEqual(503, status)
        self.assertFalse(missing_cards.exists())

    def test_recharge_app_has_no_order_creation_or_execution_route(self):
        app = mount_app(
            _fallback,
            cdk_db_path=self.cdk_db,
            order_db_path=self.order_db,
            authorize=self.authorize,
        )
        with _LoopbackServer(app) as server:
            status, _, _ = server.request(
                "POST",
                "/minimal/orders",
                body=self._json({"processing_order_ref": "new", "category": "plus"}),
                content_type="application/json",
            )
            self.assertEqual(404, status)
            status, _, _ = server.request("POST", "/minimal/execute")
            self.assertEqual(404, status)


if __name__ == "__main__":
    unittest.main()
