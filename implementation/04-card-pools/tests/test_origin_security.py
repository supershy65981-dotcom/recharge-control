from __future__ import annotations

import base64
import hashlib
import io
import unittest
from pathlib import Path
from urllib.parse import urlencode

import application as application_module
from application import SecuritySettings, create_application
from production_host_adapter import HostSecurity, HostSettings, SecuredApplication
from unified_console import UnifiedConsoleController


TRUSTED_ORIGIN = "https://worker-control.example.test"
AUTHORIZATION = "Basic " + base64.b64encode(
    b"synthetic-admin:" + b"S" * 64
).decode("ascii")


class FakeCdks:
    def __init__(self) -> None:
        self.generated: list[tuple[str, int]] = []

    def generate_codes(self, category: str, count: int):
        self.generated.append((category, count))
        return object()


class FakeAdmin:
    def __init__(self) -> None:
        self.saved: list[tuple[str, str, str]] = []

    def test_and_save_yika(self, key_id: str, secret: str):
        self.saved.append(("yika", key_id, secret))
        return object()


class ConsoleWsgiAdapter:
    def __init__(self, controller: UnifiedConsoleController) -> None:
        self.controller = controller

    def __call__(self, environ, start_response):
        length = int(environ.get("CONTENT_LENGTH") or 0)
        body = environ["wsgi.input"].read(length) if length else b""
        path = str(environ.get("PATH_INFO", ""))
        query = str(environ.get("QUERY_STRING", ""))
        target = path + (("?" + query) if query else "")
        response = self.controller.handle(
            str(environ.get("REQUEST_METHOD", "GET")),
            target,
            body,
            host_context=environ,
        )
        status = {
            200: "200 OK",
            303: "303 See Other",
            400: "400 Bad Request",
            403: "403 Forbidden",
            503: "503 Service Unavailable",
        }[response.status]
        start_response(status, list(response.headers))
        return [response.body]


class ConsoleOriginSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cdks = FakeCdks()
        self.admin = FakeAdmin()
        host_settings = HostSettings(
            Path("unused-cdks.sqlite3"),
            Path("unused-orders.sqlite3"),
            Path("unused-cards.sqlite3"),
            Path("unused-credentials"),
            "synthetic-admin",
            "S" * 64,
            TRUSTED_ORIGIN,
        )
        host_security = HostSecurity(host_settings)
        console = UnifiedConsoleController(
            object(),
            cdk_domain=self.cdks,
            admin=self.admin,
            authorize=host_security.authorize,
            verify_csrf=host_security.verify_csrf,
        )
        self.application = create_application(
            unified_console=ConsoleWsgiAdapter(console),
            security_settings=SecuritySettings(
                trusted_origin=TRUSTED_ORIGIN,
                admin_username="synthetic-admin",
                admin_token="S" * 64,
            ),
        )

    def request(
        self,
        method: str,
        path: str,
        fields: dict[str, str] | None = None,
        **headers: object,
    ):
        body = urlencode(fields or {}).encode("utf-8") if method == "POST" else b""
        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": "",
            "CONTENT_LENGTH": str(len(body)),
            "CONTENT_TYPE": "application/x-www-form-urlencoded",
            "HTTP_AUTHORIZATION": AUTHORIZATION,
            "wsgi.input": io.BytesIO(body),
            **headers,
        }
        captured = {}

        def start_response(status, response_headers):
            captured["status"] = status
            captured["headers"] = tuple(response_headers)

        list(self.application(environ, start_response))
        return captured["status"], dict(captured["headers"])

    def proxy_headers(self) -> dict[str, object]:
        return {
            "REMOTE_ADDR": "127.0.0.1",
            "HTTP_HOST": "worker-control.example.test:443",
            "HTTP_X_FORWARDED_PROTO": "https",
        }

    def test_console_get_emits_same_origin_referrer_policy(self):
        status, headers = self.request("GET", "/console")
        self.assertEqual("303 See Other", status)
        self.assertEqual("same-origin", headers["Referrer-Policy"])

    def test_console_csp_allows_only_the_exact_inline_script_and_same_origin_quote(self):
        template_path = (
            Path(application_module.__file__).resolve().parent
            / "templates"
            / "minimal_card_pool_console.html"
        )
        template = template_path.read_bytes()
        self.assertEqual(1, template.count(b"<script>"))
        self.assertEqual(1, template.count(b"</script>"))
        script = template.split(b"<script>", 1)[1].split(b"</script>", 1)[0]
        script_hash = "sha256-" + base64.b64encode(
            hashlib.sha256(script).digest()
        ).decode("ascii")

        _status, headers = self.request("GET", "/console")
        directives = {
            directive.strip().split(" ", 1)[0]: directive.strip()
            for directive in headers["Content-Security-Policy"].split(";")
            if directive.strip()
        }
        self.assertEqual(f"script-src '{script_hash}'", directives["script-src"])
        self.assertEqual("connect-src 'self'", directives["connect-src"])
        self.assertNotIn("'unsafe-inline'", directives["script-src"])
        self.assertNotIn("'nonce-", directives["script-src"])
        self.assertIn(b"amount.addEventListener('change', quoteFee)", script)
        self.assertIn(b"amount.addEventListener('blur', quoteFee)", script)
        self.assertIn(b"if (quoteKey === lastQuoteKey) return", script)
        self.assertEqual(3, script.count(b"lastQuoteKey = null;"))
        self.assertIn(b"const plaintext = values.join('\\n');", script)
        self.assertIn(b"navigator.clipboard.writeText(plaintext)", script)
        self.assertIn(b"document.execCommand('copy')", script)
        self.assertIn(b"[data-copy-session]", script)
        self.assertIn(b"[data-session-plaintext]", script)
        self.assertIn(b"Session JSON", script)

    def test_same_origin_referer_without_origin_allows_real_console_routes(self):
        generated, _headers = self.request(
            "POST",
            "/console/cdks/generate",
            {"category": "pro_20x", "quantity": "3"},
            HTTP_REFERER=TRUSTED_ORIGIN + ":443/console/cdks",
            **self.proxy_headers(),
        )
        saved, _headers = self.request(
            "POST",
            "/console/integrations/yika/save",
            {"key_id": "synthetic-yika-id", "secret": "synthetic-yika-secret"},
            HTTP_REFERER=TRUSTED_ORIGIN + ":443/console/integrations",
            **self.proxy_headers(),
        )
        self.assertEqual("303 See Other", generated)
        self.assertEqual("303 See Other", saved)
        self.assertEqual([("pro_20x", 3)], self.cdks.generated)
        self.assertEqual(
            [("yika", "synthetic-yika-id", "synthetic-yika-secret")],
            self.admin.saved,
        )

    def test_null_origin_is_rejected_even_with_same_origin_referer(self):
        status, _headers = self.request(
            "POST",
            "/console/cdks/generate",
            {"category": "plus", "quantity": "1"},
            HTTP_ORIGIN="null",
            HTTP_REFERER=TRUSTED_ORIGIN + "/console/cdks",
            **self.proxy_headers(),
        )
        self.assertEqual("403 Forbidden", status)
        self.assertEqual([], self.cdks.generated)

    def test_forwarded_and_fetch_metadata_never_replace_browser_origin(self):
        denied_headers = (
            {
                "HTTP_SEC_FETCH_SITE": "same-origin",
                **self.proxy_headers(),
            },
            {
                "HTTP_ORIGIN": "https://cross-origin.example.test",
                **self.proxy_headers(),
            },
            {
                "HTTP_REFERER": "https://cross-origin.example.test/console/cdks",
                **self.proxy_headers(),
            },
        )
        for headers in denied_headers:
            with self.subTest(headers=tuple(sorted(headers))):
                status, _response_headers = self.request(
                    "POST",
                    "/console/cdks/generate",
                    {"category": "plus", "quantity": "1"},
                    **headers,
                )
                self.assertEqual("403 Forbidden", status)
        self.assertEqual([], self.cdks.generated)

    def test_direct_request_with_configured_origin_does_not_regress(self):
        status, _headers = self.request(
            "POST",
            "/console/cdks/generate",
            {"category": "plus", "quantity": "1"},
            HTTP_ORIGIN=TRUSTED_ORIGIN,
            HTTP_HOST="127.0.0.1:8787",
            REMOTE_ADDR="127.0.0.1",
            **{"wsgi.url_scheme": "http"},
        )
        self.assertEqual("303 See Other", status)
        self.assertEqual([("plus", 1)], self.cdks.generated)


class InternalCustomerOuterCsrfBoundaryTests(unittest.TestCase):
    def _request(self, path: str):
        inner_calls: list[str] = []

        def inner(environ, start_response):
            inner_calls.append(str(environ["PATH_INFO"]))
            start_response("204 No Content", (("Content-Length", "0"),))
            return [b""]

        class RejectCsrf:
            @staticmethod
            def authorize(_context):
                return True

            @staticmethod
            def verify_csrf(_context):
                return False

        application = SecuredApplication(inner, RejectCsrf())
        captured: dict[str, object] = {}

        def start_response(status, headers):
            captured["status"] = status
            captured["headers"] = tuple(headers)

        list(
            application(
                {
                    "REQUEST_METHOD": "POST",
                    "PATH_INFO": path,
                    "wsgi.input": io.BytesIO(b""),
                },
                start_response,
            )
        )
        return captured["status"], inner_calls

    def test_exact_internal_customer_post_paths_reach_inner_bearer_boundary(self):
        for suffix in ("precheck", "preview", "submit", "query"):
            path = f"/internal/customer/v1/{suffix}"
            with self.subTest(path=path):
                status, inner_calls = self._request(path)
                self.assertEqual("204 No Content", status)
                self.assertEqual([path], inner_calls)

    def test_no_nearby_post_path_bypasses_browser_csrf(self):
        paths = (
            "/internal/customer/v1/status",
            "/internal/customer/v1/precheck/",
            "/internal/customer/v1/unknown",
            "/internal/customer/v10/precheck",
            "/console/cdks/generate",
            "/customer/session",
        )
        for path in paths:
            with self.subTest(path=path):
                status, inner_calls = self._request(path)
                self.assertEqual("403 Forbidden", status)
                self.assertEqual([], inner_calls)


if __name__ == "__main__":
    unittest.main()
