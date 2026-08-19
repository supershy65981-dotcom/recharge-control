from __future__ import annotations

import base64
import hashlib
import json
import unittest

from customer_submission import (
    PROOF_TTL_MS,
    AccountNotEligible,
    CdkPrecheck,
    CustomerSubmissionService,
    InvalidSubmissionProof,
    SubmissionProofExpired,
    SubscriptionProfile,
)


BASE_TIME_MS = 1_800_000_000_000
SECRET = b"synthetic-proof-secret-that-is-32-bytes-minimum"


def session(marker: str = "one") -> str:
    return json.dumps(
        {
            "user": {"email": "full.customer@example.test"},
            "account": {"id": "synthetic-account"},
            "accessToken": f"synthetic.{marker}.signature",
        },
        ensure_ascii=False,
        indent=2,
    )


class FakeCdkPrecheck:
    def __init__(self, category: str = "plus") -> None:
        self.category = category
        self.calls: list[str] = []
        self.write_count = 0

    def precheck(self, cdk_code: str) -> CdkPrecheck:
        self.calls.append(cdk_code)
        return CdkPrecheck(self.category)


class FakeProfilePreview:
    def __init__(self, plan: str | None = "Free") -> None:
        self.plan = plan
        self.calls = 0
        self.write_count = 0

    def preview(self, session_json: str) -> SubscriptionProfile:
        self.calls += 1
        return SubscriptionProfile(
            account_name="Synthetic Account",
            email="full.customer@example.test",
            plan=self.plan,
        )


class FakeAtomicOrders:
    def __init__(self) -> None:
        self.calls = []
        self.result = object()

    def consume_and_create(self, request):
        self.calls.append(request)
        return self.result


class CustomerSubmissionTestCase(unittest.TestCase):
    def make_service(self, *, plan: str | None = "Free"):
        cdk = FakeCdkPrecheck()
        profile = FakeProfilePreview(plan)
        atomic = FakeAtomicOrders()
        service = CustomerSubmissionService(
            cdk,
            profile,
            atomic,
            proof_secret=SECRET,
        )
        return service, cdk, profile, atomic

    def test_precheck_and_preview_are_read_only_and_trim_cdk_once(self) -> None:
        service, cdk, profile, atomic = self.make_service()
        checked = service.precheck_cdk("  Case-Sensitive-CDK  ")
        preview = service.preview_session(
            "  Case-Sensitive-CDK  ",
            session(),
            now_ms=BASE_TIME_MS,
        )
        self.assertEqual(checked.category, "plus")
        self.assertEqual(cdk.calls, ["Case-Sensitive-CDK", "Case-Sensitive-CDK"])
        self.assertEqual(profile.calls, 1)
        self.assertEqual(cdk.write_count, 0)
        self.assertEqual(profile.write_count, 0)
        self.assertEqual(atomic.calls, [])
        self.assertEqual(preview.account_name, "Synthetic Account")
        self.assertEqual(preview.email, "full.customer@example.test")
        self.assertEqual(preview.account_plan, "free")
        self.assertTrue(preview.can_submit)
        self.assertEqual(preview.expires_at_ms - preview.issued_at_ms, PROOF_TTL_MS)

    def test_free_finalize_calls_atomic_port_exactly_once_with_exact_digest(self) -> None:
        service, _, _, atomic = self.make_service()
        raw = session() + "\n"
        preview = service.preview_session(
            "Case-Sensitive-CDK", raw, now_ms=BASE_TIME_MS
        )
        result = service.finalize(
            " Case-Sensitive-CDK ",
            "plus",
            raw,
            preview.proof,
            now_ms=BASE_TIME_MS + 599_999,
        )
        self.assertIs(result, atomic.result)
        self.assertEqual(len(atomic.calls), 1)
        request = atomic.calls[0]
        self.assertEqual(request.cdk_code, "Case-Sensitive-CDK")
        self.assertEqual(request.expected_category, "plus")
        self.assertEqual(request.session_json, raw)
        self.assertEqual(
            request.session_digest,
            hashlib.sha256(raw.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(request.account_plan, "free")

    def test_proof_expires_at_exactly_ten_minutes(self) -> None:
        service, _, _, atomic = self.make_service()
        raw = session()
        preview = service.preview_session(
            "Synthetic-CDK", raw, now_ms=BASE_TIME_MS
        )
        with self.assertRaises(SubmissionProofExpired):
            service.finalize(
                "Synthetic-CDK",
                "plus",
                raw,
                preview.proof,
                now_ms=BASE_TIME_MS + PROOF_TTL_MS,
            )
        self.assertEqual(atomic.calls, [])

    def test_proof_rejects_future_issue_time_and_invalid_base64(self) -> None:
        service, _, _, atomic = self.make_service()
        raw = session()
        preview = service.preview_session(
            "Synthetic-CDK", raw, now_ms=BASE_TIME_MS
        )
        for proof, now_ms in (
            (preview.proof, BASE_TIME_MS - 1),
            ("***.***", BASE_TIME_MS + 1),
        ):
            with self.subTest(proof=proof[:8], now_ms=now_ms):
                with self.assertRaises(InvalidSubmissionProof):
                    service.finalize(
                        "Synthetic-CDK",
                        "plus",
                        raw,
                        proof,
                        now_ms=now_ms,
                    )
        self.assertEqual(atomic.calls, [])

    def test_proof_rejects_equivalent_noncanonical_base64url_without_writing(
        self,
    ) -> None:
        service, cdk, _, atomic = self.make_service()
        raw = session()
        preview = service.preview_session(
            "Synthetic-CDK", raw, now_ms=BASE_TIME_MS
        )
        payload, signature = preview.proof.split(".")
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        final_index = alphabet.index(signature[-1])
        self.assertEqual(final_index & 0b11, 0)
        variant_signature = signature[:-1] + alphabet[final_index | 0b01]
        padding = "=" * ((4 - len(signature) % 4) % 4)
        variant_padding = "=" * ((4 - len(variant_signature) % 4) % 4)
        self.assertEqual(
            base64.urlsafe_b64decode(signature + padding),
            base64.urlsafe_b64decode(variant_signature + variant_padding),
        )

        for proof in (
            f"{payload}.{variant_signature}",
            preview.proof + "=",
        ):
            with self.subTest(proof_suffix=proof[-4:]):
                with self.assertRaises(InvalidSubmissionProof):
                    service.finalize(
                        "Synthetic-CDK",
                        "plus",
                        raw,
                        proof,
                        now_ms=BASE_TIME_MS + 1,
                    )
        self.assertEqual(cdk.write_count, 0)
        self.assertEqual(atomic.calls, [])

    def test_proof_rejects_tamper_and_cdk_category_or_session_mismatch(self) -> None:
        cases = (
            ("Different-CDK", "plus", session(), None),
            ("Synthetic-CDK", "pro_5x", session(), None),
            ("Synthetic-CDK", "plus", session("changed"), None),
        )
        for cdk_code, category, raw, _ in cases:
            with self.subTest(cdk=cdk_code, category=category, raw=raw[-12:]):
                service, _, _, atomic = self.make_service()
                preview = service.preview_session(
                    "Synthetic-CDK", session(), now_ms=BASE_TIME_MS
                )
                with self.assertRaises(InvalidSubmissionProof):
                    service.finalize(
                        cdk_code,
                        category,
                        raw,
                        preview.proof,
                        now_ms=BASE_TIME_MS + 1,
                    )
                self.assertEqual(atomic.calls, [])

        service, _, _, atomic = self.make_service()
        preview = service.preview_session(
            "Synthetic-CDK", session(), now_ms=BASE_TIME_MS
        )
        payload, signature = preview.proof.split(".")
        replacement = "A" if payload[0] != "A" else "B"
        tampered = replacement + payload[1:] + "." + signature
        with self.assertRaises(InvalidSubmissionProof):
            service.finalize(
                "Synthetic-CDK",
                "plus",
                session(),
                tampered,
                now_ms=BASE_TIME_MS + 1,
            )
        self.assertEqual(atomic.calls, [])

    def test_nonfree_and_unknown_never_call_atomic_port(self) -> None:
        for plan, expected in (("Plus", "plus"), (None, "unknown")):
            with self.subTest(plan=plan):
                service, _, _, atomic = self.make_service(plan=plan)
                preview = service.preview_session(
                    "Synthetic-CDK", session(), now_ms=BASE_TIME_MS
                )
                self.assertEqual(preview.account_plan, expected)
                self.assertFalse(preview.can_submit)
                with self.assertRaises(AccountNotEligible):
                    service.finalize(
                        "Synthetic-CDK",
                        "plus",
                        session(),
                        preview.proof,
                        now_ms=BASE_TIME_MS + 1,
                    )
                self.assertEqual(atomic.calls, [])

    def test_proof_and_session_are_hidden_from_projection_repr(self) -> None:
        service, _, _, _ = self.make_service()
        raw = session()
        preview = service.preview_session(
            "Synthetic-CDK", raw, now_ms=BASE_TIME_MS
        )
        rendered = repr(preview)
        self.assertNotIn(preview.proof, rendered)
        self.assertNotIn("accessToken", rendered)
        with self.assertRaises(ValueError):
            CustomerSubmissionService(
                FakeCdkPrecheck(),
                FakeProfilePreview(),
                FakeAtomicOrders(),
                proof_secret=b"short",
            )


if __name__ == "__main__":
    unittest.main()
