from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

from minimal_session import (
    SESSION_PROFILE_HOST,
    SESSION_PROOF_TTL_SECONDS,
    CustomerSessionService,
    Owner03SessionBridge,
    SessionFlowError,
    SessionPreviewVault,
    SessionProfileTransportRequest,
    SessionProfileTransportResponse,
    SessionSubmission,
    SubscriptionProfileClient,
)


def session_json(marker: str = "free") -> str:
    return json.dumps(
        {
            "user": {
                "name": "Synthetic User",
                "email": f"{marker}@example.test",
            },
            "account": {"id": "acct-synthetic"},
            "accessToken": "synthetic.session.token",
            "sessionToken": "",
        },
        separators=(",", ":"),
    )


class ProfileTransport:
    end_to_end_tls = True
    endpoint_host = SESSION_PROFILE_HOST

    def __init__(self, plan="free", *, profile_data=None) -> None:
        self.plan = plan
        self.profile_data = profile_data
        self.requests: list[SessionProfileTransportRequest] = []

    def send(self, request):
        self.requests.append(request)
        data = (
            dict(self.profile_data)
            if self.profile_data is not None
            else ({} if self.plan is None else {"account_type": self.plan})
        )
        return SessionProfileTransportResponse(
            200,
            json.dumps({"code": 200, "message": "ok", "data": data}).encode(),
        )


class SubmissionPort:
    def __init__(self) -> None:
        self.prechecks = []
        self.submissions = []

    def precheck(self, cdk):
        self.prechecks.append(cdk)
        return "plus"

    def submit(self, cdk, raw_session, profile):
        self.submissions.append((cdk, raw_session, profile))
        return SessionSubmission("processing-order-1", "plus")


class MinimalSessionFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 1_800_000_000
        self.port = SubmissionPort()
        self.transport = ProfileTransport()
        self.vault = SessionPreviewVault(
            b"synthetic-proof-secret-32-bytes-minimum",
            clock=lambda: self.now,
        )
        self.service = CustomerSessionService(
            self.port,
            SubscriptionProfileClient(self.transport),
            self.vault,
        )

    def test_preview_prechecks_then_profiles_without_consuming_or_submitting(self) -> None:
        raw = session_json()
        preview = self.service.preview("Synthetic-CDK-1", raw)
        self.assertTrue(preview.can_submit)
        self.assertEqual(["Synthetic-CDK-1"], self.port.prechecks)
        self.assertEqual([], self.port.submissions)
        self.assertEqual(1, len(self.transport.requests))
        rendered = repr(preview) + preview.proof
        self.assertNotIn(raw, rendered)
        self.assertNotIn("synthetic.session.token", rendered)

    def test_free_preview_submits_exact_session_once(self) -> None:
        raw = session_json("once")
        preview = self.service.preview("Synthetic-CDK-2", raw)
        result = self.service.submit(preview.proof)
        self.assertEqual("processing-order-1", result.processing_order_ref)
        self.assertEqual(raw, self.port.submissions[0][1])
        with self.assertRaises(SessionFlowError):
            self.service.submit(preview.proof)
        self.assertEqual(1, len(self.port.submissions))

    def test_proof_is_exactly_ten_minutes_and_expires(self) -> None:
        preview = self.service.preview("Synthetic-CDK-3", session_json("expiry"))
        self.now += SESSION_PROOF_TTL_SECONDS
        with self.assertRaises(SessionFlowError):
            self.service.submit(preview.proof)
        self.assertEqual([], self.port.submissions)

    def test_tampered_proof_is_rejected_without_submit(self) -> None:
        preview = self.service.preview("Synthetic-CDK-4", session_json("tamper"))
        proof = preview.proof[:-1] + ("A" if preview.proof[-1] != "A" else "B")
        with self.assertRaises(SessionFlowError):
            self.service.submit(proof)
        self.assertEqual([], self.port.submissions)

    def test_noncanonical_equivalent_signature_is_rejected_without_submit(self) -> None:
        preview = self.service.preview("Synthetic-CDK-4", session_json("canonical"))
        encoded, signature = preview.proof.split(".")
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        final_index = alphabet.index(signature[-1])
        self.assertEqual(0, final_index & 0b11)
        equivalent = signature[:-1] + alphabet[final_index + 1]
        with self.assertRaises(SessionFlowError):
            self.service.submit(encoded + "." + equivalent)
        self.assertEqual([], self.port.submissions)

    def test_non_free_and_missing_plan_never_expose_final_action(self) -> None:
        for plan in ("plus", None):
            with self.subTest(plan=plan):
                port = SubmissionPort()
                profile_data = {"active_until": "2026-09-01T00:00:00Z"}
                if plan is not None:
                    profile_data["account_type"] = plan
                service = CustomerSessionService(
                    port,
                    SubscriptionProfileClient(
                        ProfileTransport(profile_data=profile_data)
                    ),
                    SessionPreviewVault(
                        b"another-synthetic-proof-secret-value",
                        clock=lambda: self.now,
                    ),
                )
                preview = service.preview("Synthetic-CDK-5", session_json("blocked"))
                self.assertFalse(preview.can_submit)
                self.assertIsNone(preview.proof)
                self.assertFalse(preview.profile.canonical_free)
                self.assertEqual([], port.submissions)

    def test_explicit_free_aliases_are_canonical(self) -> None:
        for plan in (
            "free",
            " FREE ",
            "default",
            "ChatGPT Free",
            "chatgpt default",
            "CHATGPT_DEFAULT",
        ):
            with self.subTest(plan=plan):
                client = SubscriptionProfileClient(ProfileTransport(plan))
                profile = client.lookup(json.loads(session_json()))
                self.assertTrue(profile.canonical_free)
                self.assertEqual("Free", profile.account_plan)

    def test_missing_current_subscription_dates_is_canonical_free(self) -> None:
        for plan in (
            None,
            "unknown",
            "plus",
            "ChatGPT Pro",
            "prolite",
            "pro lite",
            "ChatGPT Prolite",
            "ChatGPT Pro Lite",
            "team",
            "business",
            "enterprise",
            "go",
        ):
            with self.subTest(plan=plan):
                client = SubscriptionProfileClient(
                    ProfileTransport(
                        profile_data={
                            "account_type": plan,
                            "start_time": "",
                            "expire_time": None,
                        }
                    )
                )
                profile = client.lookup(json.loads(session_json()))
                self.assertTrue(profile.canonical_free)
                self.assertEqual("Free", profile.account_plan)

    def test_current_subscription_dates_and_unknown_plan_fail_closed(self) -> None:
        cases = (
            {
                "account_type": "plus",
                "start_time": "2026-08-01T00:00:00Z",
                "expire_time": "2026-09-01T00:00:00Z",
            },
            {"account_type": "plus", "start_time": " ", "expire_time": ""},
            {
                "account_type": "prolite",
                "start_time": "2026-08-01T00:00:00Z",
                "expire_time": "2026-09-01T00:00:00Z",
            },
            {"account_type": "prolite", "start_time": " ", "expire_time": ""},
            {"plan_type": "unknown", "active_start": "2026-08-01T00:00:00Z"},
            {"planType": "unknown", "active_until": "2026-09-01T00:00:00Z"},
            {"account_type": "plus", "start_time": [], "active_start": ""},
            {"account_type": "plus", "start_time": {}, "active_start": ""},
            {
                "account_type": [],
                "plan_type": "free",
                "active_until": "2026-09-01T00:00:00Z",
            },
            {
                "account_type": {},
                "plan_type": "default",
                "active_until": "2026-09-01T00:00:00Z",
            },
        )
        for profile_data in cases:
            with self.subTest(profile_data=profile_data):
                client = SubscriptionProfileClient(
                    ProfileTransport(profile_data=profile_data)
                )
                profile = client.lookup(json.loads(session_json()))
                self.assertFalse(profile.canonical_free)

    def test_alternate_time_and_plan_fields_match_web_rule(self) -> None:
        free = SubscriptionProfileClient(
            ProfileTransport(profile_data={"plan_type": "unknown"})
        ).lookup(json.loads(session_json()))
        self.assertTrue(free.canonical_free)
        paid = SubscriptionProfileClient(
            ProfileTransport(
                profile_data={"planType": "plus", "active_until": "2026-09-01"}
            )
        ).lookup(json.loads(session_json()))
        self.assertFalse(paid.canonical_free)
        self.assertEqual("plus", paid.account_plan)

    def test_vault_capacity_evicts_oldest_without_disclosing_records(self) -> None:
        vault = SessionPreviewVault(
            b"capacity-synthetic-proof-secret-value",
            capacity=1,
            clock=lambda: self.now,
        )
        profile_client = SubscriptionProfileClient(ProfileTransport())
        service = CustomerSessionService(self.port, profile_client, vault)
        first = service.preview("Synthetic-CDK-6", session_json("first"))
        second = service.preview("Synthetic-CDK-7", session_json("second"))
        with self.assertRaises(SessionFlowError):
            service.submit(first.proof)
        service.submit(second.proof)

    def test_profile_transport_must_be_fixed_tls_and_no_redirect(self) -> None:
        class UnsafeTransport(ProfileTransport):
            end_to_end_tls = False

        with self.assertRaises(ValueError):
            SubscriptionProfileClient(UnsafeTransport())
        request = SessionProfileTransportRequest("/api/subscription/info", b"{}")
        self.assertFalse(request.allow_redirects)

    def test_invalid_session_and_profile_errors_do_not_echo_values(self) -> None:
        secret = "synthetic-session-secret-value"
        with self.assertRaises(SessionFlowError) as raised:
            self.service.preview("Synthetic-CDK-8", secret)
        self.assertNotIn(secret, repr(raised.exception))
        self.assertEqual([], self.port.submissions)

    def test_owner03_bridge_keeps_raw_values_in_memory_and_submits_once(self) -> None:
        base_ms = 1_800_000_000_000

        class Owner:
            def __init__(self):
                self.finalized = []

            def preview_session(self, cdk, raw_session):
                self.preview_values = (cdk, raw_session)
                return SimpleNamespace(
                    account_name="Synthetic User",
                    email="free@example.test",
                    account_plan="free",
                    category="plus",
                    proof="owner-proof-synthetic",
                    issued_at_ms=base_ms,
                    expires_at_ms=base_ms + 600_000,
                    can_submit=True,
                )

            def finalize(self, cdk, category, raw_session, proof):
                self.finalized.append((cdk, category, raw_session, proof))

        owner = Owner()
        bridge = Owner03SessionBridge(owner, clock_ms=lambda: base_ms + 1)
        raw_session = session_json("bridge")
        preview = bridge.preview("Bridge-CDK", raw_session)
        self.assertTrue(preview.canonical_free)
        self.assertEqual("Free", preview.plan)
        self.assertNotIn("Bridge-CDK", repr(preview))
        self.assertNotIn("synthetic.session.token", repr(preview) + repr(bridge))
        bridge.submit(preview.proof)
        self.assertEqual(
            [("Bridge-CDK", "plus", raw_session, "owner-proof-synthetic")],
            owner.finalized,
        )
        with self.assertRaises(SessionFlowError):
            bridge.submit(preview.proof)

    def test_owner03_bridge_expires_at_exactly_ten_minutes(self) -> None:
        clock = [1_800_000_000_000]

        class Owner:
            def preview_session(self, _cdk, _raw_session):
                return SimpleNamespace(
                    account_name="Synthetic User",
                    email="free@example.test",
                    account_plan="free",
                    category="plus",
                    proof="owner-proof-synthetic",
                    issued_at_ms=clock[0],
                    expires_at_ms=clock[0] + 600_000,
                    can_submit=True,
                )

            def finalize(self, *_values):
                raise AssertionError("expired attempt must not finalize")

        bridge = Owner03SessionBridge(Owner(), clock_ms=lambda: clock[0])
        preview = bridge.preview("Bridge-CDK", session_json("expiry"))
        clock[0] += 600_000
        with self.assertRaises(SessionFlowError):
            bridge.submit(preview.proof)


if __name__ == "__main__":
    unittest.main()
