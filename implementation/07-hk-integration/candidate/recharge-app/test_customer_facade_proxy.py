import asyncio
import importlib.util
import io
import json
import os
import stat
import sys
import types
import unittest
import urllib.error
from pathlib import Path
from unittest import mock


APP_PATH = Path(__file__).with_name("app.py")


def load_app():
    fake_fastapi = types.ModuleType("fastapi")

    class FakeFastAPI:
        def get(self, *_args, **_kwargs):
            return lambda function: function

        post = get

    class FakeRequestType:
        pass

    fake_fastapi.FastAPI = FakeFastAPI
    fake_fastapi.Form = lambda default=None, **_kwargs: default
    fake_fastapi.Request = FakeRequestType
    fake_responses = types.ModuleType("fastapi.responses")

    class FakeJSONResponse:
        def __init__(self, content, status_code=200, **_kwargs):
            self.status_code = status_code
            self.body = json.dumps(content, ensure_ascii=False).encode("utf-8")

    class FakeHTMLResponse(FakeJSONResponse):
        def __init__(self, content, status_code=200, **_kwargs):
            self.status_code = status_code
            self.body = str(content).encode("utf-8")

    fake_responses.JSONResponse = FakeJSONResponse
    fake_responses.HTMLResponse = FakeHTMLResponse
    fake_adapter = types.ModuleType("session_profile_adapter")
    fake_adapter.AideSessionProfileAdapter = lambda **_kwargs: object()
    fake_adapter.INVALID_SESSION_PUBLIC_MESSAGE = "invalid session"
    fake_adapter.SessionProfileAdapterError = RuntimeError
    fake_adapter.normalize_session_profile = lambda *_args: {}
    module_names = ("fastapi", "fastapi.responses", "session_profile_adapter")
    previous = {name: sys.modules.get(name) for name in module_names}
    sys.modules["fastapi"] = fake_fastapi
    sys.modules["fastapi.responses"] = fake_responses
    sys.modules["session_profile_adapter"] = fake_adapter
    environment = {
        "WORKER_API_TOKEN": "w" * 40,
        "WECOM_CALLBACK_TOKEN": "token123",
        "WECOM_CALLBACK_AES_KEY": "A" * 43,
        "SERVERCHAN_PROXY_KEY": "s" * 32,
    }
    try:
        with mock.patch.dict(os.environ, environment, clear=False):
            specification = importlib.util.spec_from_file_location(
                "candidate_recharge_app", APP_PATH
            )
            module = importlib.util.module_from_spec(specification)
            assert specification.loader is not None
            specification.loader.exec_module(module)
            return module
    finally:
        for name, value in previous.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


class FakeResponse:
    def __init__(self, status, document):
        self.status = status
        self._body = json.dumps(document, ensure_ascii=False).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, limit=-1):
        return self._body if limit < 0 else self._body[:limit]


class FakeRequest:
    def __init__(self, document):
        self._document = document

    async def json(self):
        return self._document


class CustomerFacadeProxyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_app()

    def test_missing_shared_token_fails_closed_without_network(self):
        with mock.patch.dict(
            os.environ,
            {"CONTROL_INTERNAL_TOKEN": "", "CONTROL_ADMIN_TOKEN": ""},
            clear=False,
        ), mock.patch.object(
            self.module.urllib.request, "urlopen"
        ) as urlopen, mock.patch.object(
            self.module, "_control_internal_token_from_file", return_value=None
        ):
            status, document = self.module._control_internal_request("status")
        self.assertEqual(status, 503)
        self.assertEqual(
            document,
            {"ok": False, "closed": True, "message": "系统维护中"},
        )
        urlopen.assert_not_called()

    def test_env_scanner_decodes_only_the_token_line(self):
        token = "a" * 40
        self.assertEqual(
            self.module._scan_control_admin_token(
                io.BytesIO(
                    b"UNRELATED_INVALID_UTF8=\xff\xfe\n"
                    + b"CONTROL_ADMIN_TOKEN='"
                    + token.encode("ascii")
                    + b"'\n"
                )
            ),
            token,
        )

    def test_env_scanner_rejects_invalid_utf8_token_line(self):
        self.assertIsNone(
            self.module._scan_control_admin_token(
                io.BytesIO(b"CONTROL_ADMIN_TOKEN=" + b"a" * 39 + b"\xff\n")
            )
        )

    def test_env_scanner_rejects_duplicate_overlong_and_nul_lines(self):
        token_line = b"CONTROL_ADMIN_TOKEN=" + b"a" * 40 + b"\n"
        self.assertIsNone(
            self.module._scan_control_admin_token(
                io.BytesIO(token_line + token_line)
            )
        )
        self.assertIsNone(
            self.module._scan_control_admin_token(
                io.BytesIO(b"X=" + b"a" * self.module.CONTROL_ENV_MAX_LINE_BYTES + b"\n")
            )
        )
        self.assertIsNone(
            self.module._scan_control_admin_token(
                io.BytesIO(b"CONTROL_ADMIN_TOKEN=" + b"a" * 32 + b"\x00\n")
            )
        )

    def test_env_file_loader_rejects_unsafe_metadata(self):
        metadata = types.SimpleNamespace(
            st_mode=stat.S_IFREG | 0o600,
            st_uid=0,
            st_gid=999,
            st_size=80,
        )
        fake_group = types.ModuleType("grp")
        fake_group.getgrnam = lambda _name: types.SimpleNamespace(gr_gid=999)
        with mock.patch.object(self.module.os, "name", "posix"), mock.patch.object(
            self.module.os, "geteuid", return_value=0, create=True
        ), mock.patch.object(
            self.module.Path, "is_symlink", return_value=False
        ), mock.patch.object(
            self.module.os, "open", return_value=17
        ), mock.patch.object(
            self.module.os, "fstat", return_value=metadata
        ), mock.patch.object(self.module.os, "close") as close_descriptor, mock.patch.dict(
            sys.modules, {"grp": fake_group}
        ):
            self.assertIsNone(self.module._control_internal_token_from_file())
        close_descriptor.assert_called_once_with(17)

    def test_env_file_loader_closes_descriptor_after_bounded_scan(self):
        token = "a" * 40
        payload = b"UNRELATED_INVALID_UTF8=\xff\xfe\nCONTROL_ADMIN_TOKEN=" + token.encode("ascii") + b"\n"
        metadata = types.SimpleNamespace(
            st_mode=stat.S_IFREG | 0o640,
            st_uid=0,
            st_gid=999,
            st_size=len(payload),
        )
        fake_group = types.ModuleType("grp")
        fake_group.getgrnam = lambda _name: types.SimpleNamespace(gr_gid=999)
        stream = io.BytesIO(payload)
        with mock.patch.object(self.module.os, "name", "posix"), mock.patch.object(
            self.module.os, "geteuid", return_value=0, create=True
        ), mock.patch.object(
            self.module.Path, "is_symlink", return_value=False
        ), mock.patch.object(
            self.module.os, "open", return_value=19
        ), mock.patch.object(
            self.module.os, "fstat", return_value=metadata
        ), mock.patch.object(
            self.module.os, "fdopen", return_value=stream
        ), mock.patch.object(
            self.module.os, "close"
        ) as close_descriptor, mock.patch.dict(sys.modules, {"grp": fake_group}):
            self.assertEqual(self.module._control_internal_token_from_file(), token)
        close_descriptor.assert_called_once_with(19)

    def test_env_file_loader_requires_root_process(self):
        with mock.patch.object(self.module.os, "name", "posix"), mock.patch.object(
            self.module.os, "geteuid", return_value=1000, create=True
        ), mock.patch.object(self.module.os, "open") as open_file:
            self.assertIsNone(self.module._control_internal_token_from_file())
        open_file.assert_not_called()

    def test_internal_request_is_loopback_bearer_and_exact_json(self):
        with mock.patch.dict(
            os.environ, {"CONTROL_INTERNAL_TOKEN": "t" * 40}, clear=False
        ), mock.patch.object(
            self.module.urllib.request,
            "urlopen",
            return_value=FakeResponse(200, {"ok": True, "unused": True}),
        ) as urlopen:
            status, document = self.module._control_internal_request(
                "precheck", {"code": "SS" + "A" * 19}
            )
        self.assertEqual((status, document), (200, {"ok": True, "unused": True}))
        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "http://127.0.0.1:8787/internal/customer/v1/precheck",
        )
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.headers["Authorization"], "Bearer " + "t" * 40)
        self.assertEqual(json.loads(request.data), {"code": "SS" + "A" * 19})
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 12)
        self.assertGreater(urlopen.call_args.kwargs["timeout"], 8)

    def test_public_query_precheck_sends_only_code(self):
        with mock.patch.object(
            self.module,
            "_control_internal_request",
            return_value=(200, {"ok": True, "unused": False}),
        ) as internal:
            response = asyncio.run(
                self.module.api_query(FakeRequest({"code": "SS" + "A" * 19}))
            )
        self.assertEqual(response.status_code, 200)
        internal.assert_called_once_with("precheck", {"code": "SS" + "A" * 19})

    def test_public_order_query_sends_only_code_for_order_projection(self):
        projection = {
            "ok": True,
            "found": False,
            "status": "not_found",
            "status_label": "无效",
            "message": "CDK不存在或已失效",
            "email": "",
            "account_plan": "",
        }
        with mock.patch.object(
            self.module, "_control_internal_request", return_value=(200, projection)
        ) as internal:
            response = asyncio.run(
                self.module.api_order_query(FakeRequest({"code": "SS" + "A" * 19}))
            )
        self.assertEqual(response.status_code, 200)
        internal.assert_called_once_with(
            "query",
            {"code": "SS" + "A" * 19},
        )

    def test_public_order_query_rejects_session_and_extra_fields(self):
        for payload in (
            {"code": "SS" + "A" * 19, "account": '{"session":true}'},
            {"code": "SS" + "A" * 19, "extra": True},
        ):
            with self.subTest(payload=payload), mock.patch.object(
                self.module, "_control_internal_request"
            ) as internal:
                response = asyncio.run(self.module.api_order_query(FakeRequest(payload)))
            self.assertEqual(response.status_code, 400)
            internal.assert_not_called()

    def test_public_submit_forwards_only_validation_token(self):
        with mock.patch.object(
            self.module,
            "_control_internal_request",
            return_value=(
                200,
                {"ok": True, "status": "submitted", "message": "订单已提交"},
            ),
        ) as internal:
            response = asyncio.run(
                self.module.api_submit(
                    FakeRequest(
                        {"session_validation_token": "proof-token"}
                    )
                )
            )
        self.assertEqual(response.status_code, 200)
        internal.assert_called_once_with(
            "submit", {"validation_token": "proof-token"}
        )

    def test_public_submit_rejects_code_or_session_before_internal_call(self):
        for extra in (
            {"code": "SS" + "A" * 19},
            {"account": '{"session":true}'},
        ):
            payload = {"session_validation_token": "proof-token", **extra}
            with self.subTest(extra=next(iter(extra))), mock.patch.object(
                self.module, "_control_internal_request"
            ) as internal:
                response = asyncio.run(
                    self.module.api_submit(FakeRequest(payload))
                )
            self.assertEqual(response.status_code, 400)
            internal.assert_not_called()

    def test_precheck_auth_failure_is_mapped_to_maintenance(self):
        error = urllib.error.HTTPError(
            "http://127.0.0.1:8787/internal/customer/v1/precheck",
            401,
            "Unauthorized",
            {},
            None,
        )
        error.read = lambda _limit=-1: b'{"ok":false,"message":"unauthorized"}'
        with mock.patch.dict(
            os.environ, {"CONTROL_INTERNAL_TOKEN": "t" * 40}, clear=False
        ), mock.patch.object(
            self.module.urllib.request, "urlopen", side_effect=error
        ):
            status, document = self.module._control_internal_request(
                "precheck", {"code": "SS" + "A" * 19}
            )
            response = self.module._internal_json_response(status, document)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(json.loads(response.body), {
            "ok": False,
            "closed": True,
            "message": "系统维护中",
        })

    def test_frontend_has_no_timer_and_order_query_uses_only_code(self):
        source = APP_PATH.read_text(encoding="utf-8")
        self.assertNotIn("setInterval(refreshServiceStatus", source)
        self.assertIn('window.addEventListener("pageshow", refreshServiceStatus)', source)
        self.assertIn('window.addEventListener("focus", refreshServiceStatus)', source)
        self.assertNotIn('id="querySession"', source)
        self.assertNotIn('for="querySession"', source)
        self.assertIn('post("/api/order-query", {code})', source)
        self.assertNotIn('post("/api/query", {code, account:', source)

    def test_every_submission_action_refreshes_gate_before_use(self):
        source = APP_PATH.read_text(encoding="utf-8")
        validate_start = source.index("async function validateCodeForSubmission()")
        final_start = source.index("async function submitFinalOrder()")
        query_start = source.index("async function runQuery()")
        session_start = source.index(
            'document.getElementById("sessionForm").addEventListener("submit"'
        )
        validate_block = source[validate_start:final_start]
        final_block = source[final_start:query_start]
        session_block = source[session_start:source.index(
            'document.getElementById("backToCodeBtn")', session_start
        )]
        for block in (validate_block, final_block, session_block):
            refresh_position = block.index("await refreshServiceStatus();")
            gate_position = block.index("if (!submissionsEnabled)")
            self.assertLess(refresh_position, gate_position)
        query_block = source[query_start:source.index(
            'document.getElementById("submitTab")', query_start
        )]
        self.assertNotIn("refreshServiceStatus", query_block)
        self.assertNotIn("submissionsEnabled", query_block)

    def test_final_frontend_sends_only_proof_and_uses_browser_state(self):
        source = APP_PATH.read_text(encoding="utf-8")
        start = source.index("async function submitFinalOrder()")
        end = source.index("function queryDetail", start)
        block = source[start:end]
        post_start = block.index('await post("/api/submit", {')
        post_end = block.index("});", post_start) + 3
        payload_block = block[post_start:post_end]
        self.assertIn("session_validation_token: selectedSessionProof", payload_block)
        self.assertNotIn("selectedCode", payload_block)
        self.assertNotIn("selectedSession,", payload_block)
        self.assertIn(
            'document.getElementById("successCode").textContent = selectedCode;',
            block,
        )
        self.assertIn(
            'document.getElementById("successAccount").textContent = selectedPreview.accountName;',
            block,
        )

    def test_frontend_only_enables_final_submit_for_eligible_preview_with_proof(self):
        source = APP_PATH.read_text(encoding="utf-8")
        self.assertIn("let selectedAccountEligible = false;", source)
        self.assertIn(
            "!submissionsEnabled || !selectedAccountEligible || !selectedSessionProof",
            source,
        )

        session_start = source.index(
            'document.getElementById("sessionForm").addEventListener("submit"'
        )
        session_end = source.index(
            'document.getElementById("backToCodeBtn")', session_start
        )
        session_block = source[session_start:session_end]
        eligibility_gate = session_block.index("if (data.can_submit !== true)")
        proof_gate = session_block.index(
            'if (typeof data.validation_token !== "string" || !data.validation_token.trim())'
        )
        proof_save = session_block.index(
            "selectedSessionProof = data.validation_token.trim();"
        )
        step_three = session_block.index("setStep(3);")
        self.assertLess(eligibility_gate, proof_gate)
        self.assertLess(proof_gate, proof_save)
        self.assertLess(proof_save, step_three)
        self.assertIn(
            'accountPlan: "ChatGPT Default（免费版）"',
            session_block,
        )
        self.assertIn(
            "仅 ChatGPT Default（免费版）账户可以充值",
            session_block,
        )

        final_start = source.index("async function submitFinalOrder()")
        final_end = source.index("function queryDetail", final_start)
        final_block = source[final_start:final_end]
        final_guard = final_block.index(
            "if (!selectedAccountEligible || !selectedSessionProof)"
        )
        final_post = final_block.index('await post("/api/submit", {')
        self.assertLess(final_guard, final_post)
        self.assertIn(
            "仅 ChatGPT Default（免费版）账户可以充值",
            final_block,
        )


if __name__ == "__main__":
    unittest.main()
