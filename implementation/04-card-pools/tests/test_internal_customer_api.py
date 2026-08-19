from __future__ import annotations

import io
import json
import unittest

from application import CustomerSessionPreview, SYSTEM_MAINTENANCE_PUBLIC_MESSAGE
from internal_customer_api import InternalCustomerApi, InternalCustomerApiWsgi


TOKEN = "I" * 64


class MutableChannel:
    def __init__(self, enabled: object = True) -> None:
        self.enabled = enabled

    def is_enabled(self):
        return self.enabled


class MemorySession:
    def __init__(self) -> None:
        self.proof = "p" * 32
        self.canonical_free = True
        self.preview_calls = 0
        self.submit_calls = 0

    def preview(self, _code: str, _session_json: str) -> CustomerSessionPreview:
        self.preview_calls += 1
        return CustomerSessionPreview(
            "Synthetic User",
            "synthetic@example.test",
            "Free" if self.canonical_free else "plus",
            self.proof,
            "2026-08-12T00:10:00Z",
            self.canonical_free,
        )

    def submit(self, proof: str) -> None:
        if proof != self.proof:
            raise RuntimeError("invalid proof")
        self.submit_calls += 1
        self.proof = "consumed"


class Lookup:
    def resolve_customer_code(self, code: str):
        if code == "unused-code":
            return type("Cdk", (), {"is_consumed": False})()
        if code == "used-code":
            return type("Cdk", (), {"is_consumed": True})()
        raise RuntimeError("unknown")


class Orders:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def lookup(self, code: str):
        self.calls.append(code)
        if code == "used-code":
            return type(
                "View",
                (),
                {
                    "found": True,
                    "status": "processing",
                    "status_label": "处理中",
                    "message": "充值正在处理中",
                    "email": "synthetic@example.test",
                    "plan": "ChatGPT Plus",
                },
            )()
        return type("View", (), {"found": False})()


class InternalCustomerApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.channel = MutableChannel()
        self.session = MemorySession()
        self.orders = Orders()
        self.application = InternalCustomerApiWsgi(
            InternalCustomerApi(
                token=TOKEN,
                channel=self.channel,
                session=self.session,
                cdks=Lookup(),
                customer_orders=self.orders,
            )
        )

    def call(
        self,
        path: str,
        *,
        method: str = "POST",
        document: object | None = None,
        address: str = "127.0.0.1",
        token: str = TOKEN,
    ):
        body = b"" if document is None else json.dumps(document).encode("utf-8")
        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": "",
            "CONTENT_LENGTH": str(len(body)),
            "CONTENT_TYPE": "application/json",
            "REMOTE_ADDR": address,
            "HTTP_AUTHORIZATION": "Bearer " + token,
            "wsgi.input": io.BytesIO(body),
        }
        captured = {}

        def start_response(status, headers):
            captured["status"] = status
            captured["headers"] = dict(headers)

        payload = b"".join(self.application(environ, start_response))
        return captured["status"], captured["headers"], json.loads(payload)

    def test_requires_both_loopback_and_exact_bearer_token(self) -> None:
        for address, token in (("203.0.113.8", TOKEN), ("127.0.0.1", "X" * 64)):
            with self.subTest(address=address, token=token[0]):
                status, headers, payload = self.call(
                    "/internal/customer/v1/status",
                    method="GET",
                    address=address,
                    token=token,
                )
                self.assertEqual("401 Unauthorized", status)
                self.assertFalse(payload["ok"])
                self.assertEqual("no-store", headers["Cache-Control"])

    def test_status_fails_closed_and_submission_routes_do_no_work_when_closed(self) -> None:
        self.channel.enabled = False
        status, _, payload = self.call(
            "/internal/customer/v1/status", method="GET"
        )
        self.assertEqual("200 OK", status)
        self.assertEqual(
            {
                "ok": True,
                "submissions_enabled": False,
                "status": "closed",
                "message": SYSTEM_MAINTENANCE_PUBLIC_MESSAGE,
            },
            payload,
        )
        for path, document in (
            ("precheck", {"code": "unused-code"}),
            ("preview", {"code": "unused-code", "session_json": "secret"}),
            ("submit", {"validation_token": "p" * 32}),
        ):
            with self.subTest(path=path):
                status, _, payload = self.call(
                    "/internal/customer/v1/" + path, document=document
                )
                self.assertEqual("503 Service Unavailable", status)
                self.assertEqual(
                    {"ok": False, "closed": True, "message": SYSTEM_MAINTENANCE_PUBLIC_MESSAGE},
                    payload,
                )
        self.assertEqual(0, self.session.preview_calls)
        self.assertEqual(0, self.session.submit_calls)

    def test_precheck_only_discloses_unused_boolean(self) -> None:
        results = {}
        for code in ("unused-code", "used-code", "unknown-code"):
            status, _, payload = self.call(
                "/internal/customer/v1/precheck", document={"code": code}
            )
            self.assertEqual("200 OK", status)
            results[code] = payload
        self.assertEqual({"ok": True, "unused": True}, results["unused-code"])
        self.assertEqual({"ok": True, "unused": False}, results["used-code"])
        self.assertEqual(results["used-code"], results["unknown-code"])

    def test_preview_and_submit_reuse_one_in_memory_single_use_proof(self) -> None:
        status, _, preview = self.call(
            "/internal/customer/v1/preview",
            document={"code": "unused-code", "session_json": "synthetic-session"},
        )
        self.assertEqual("200 OK", status)
        self.assertEqual("p" * 32, preview["validation_token"])
        self.assertTrue(preview["can_submit"])
        status, _, submitted = self.call(
            "/internal/customer/v1/submit",
            document={"validation_token": preview["validation_token"]},
        )
        self.assertEqual("200 OK", status)
        self.assertEqual("submitted", submitted["status"])
        status, _, replay = self.call(
            "/internal/customer/v1/submit",
            document={"validation_token": preview["validation_token"]},
        )
        self.assertEqual("409 Conflict", status)
        self.assertFalse(replay["ok"])

    def test_non_free_preview_never_exposes_validation_token(self) -> None:
        self.session.canonical_free = False
        status, _, preview = self.call(
            "/internal/customer/v1/preview",
            document={"code": "unused-code", "session_json": "synthetic-session"},
        )
        self.assertEqual("200 OK", status)
        self.assertFalse(preview["can_submit"])
        self.assertEqual("", preview["validation_token"])
        self.assertNotIn(self.session.proof, json.dumps(preview))
        self.assertEqual(0, self.session.submit_calls)

    def test_preview_allows_pretty_json_whitespace_but_rejects_other_controls(self) -> None:
        pretty = '{\n\t"accessToken": "synthetic"\r\n}'
        status, _, payload = self.call(
            "/internal/customer/v1/preview",
            document={"code": "unused-code", "session_json": pretty},
        )
        self.assertEqual("200 OK", status)
        self.assertTrue(payload["ok"])
        status, _, payload = self.call(
            "/internal/customer/v1/preview",
            document={"code": "unused-code", "session_json": '{"x":"bad\u0000"}'},
        )
        self.assertEqual("400 Bad Request", status)
        self.assertFalse(payload["ok"])

    def test_query_remains_open_and_requires_only_exact_cdk(self) -> None:
        self.channel.enabled = False
        status, _, found = self.call(
            "/internal/customer/v1/query",
            document={"code": "used-code"},
        )
        self.assertEqual("200 OK", status)
        self.assertTrue(found["found"])
        self.assertEqual("synthetic@example.test", found["email"])
        status, _, hidden = self.call(
            "/internal/customer/v1/query",
            document={"code": "USED-code"},
        )
        self.assertEqual("200 OK", status)
        self.assertFalse(hidden["found"])
        self.assertEqual("", hidden["email"])
        self.assertNotIn("synthetic@example.test", json.dumps(hidden))
        self.assertEqual(["used-code", "USED-code"], self.orders.calls)

    def test_exact_json_contract_rejects_extra_fields(self) -> None:
        status, _, payload = self.call(
            "/internal/customer/v1/query",
            document={"code": "used-code", "session_json": "must-not-be-accepted"},
        )
        self.assertEqual("400 Bad Request", status)
        self.assertFalse(payload["ok"])
        self.assertEqual([], self.orders.calls)


if __name__ == "__main__":
    unittest.main()
