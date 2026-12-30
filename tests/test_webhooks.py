"""Webhook signature verification + typed canonical ``2027-02-01`` event parsing."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

import pytest

from lenz_io import (
    CertificateTimestamped,
    CertificateWithdrawn,
    CheckEvent,
    LenzWebhooks,
    LenzWebhookSignatureError,
    ReviewContinuationEvent,
    ReviewEvent,
    WebhookEvent,
    parse_webhook,
    verify_signature,
)

SECRET = "whsec_test_abc123"


def _sign(body: bytes, secret: str = SECRET) -> str:
    mac = hmac.new(secret.encode(), body, hashlib.sha256)
    return f"sha256={mac.hexdigest()}"


def _payload(event: str, **extra) -> bytes:
    base = {
        "event": event,
        "event_id": "evt_123",
        "attempt": 1,
        "delivered_at": datetime.now(timezone.utc).isoformat(),
        **extra,
    }
    return json.dumps(base).encode()


class TestVerifySignature:
    def test_valid_signature_returns_true(self) -> None:
        body = b'{"x": 1}'
        sig = _sign(body)
        assert verify_signature(body, sig, SECRET) is True

    def test_tampered_body_raises(self) -> None:
        body = b'{"x": 1}'
        sig = _sign(body)
        with pytest.raises(LenzWebhookSignatureError):
            verify_signature(body + b" ", sig, SECRET)

    def test_missing_signature_raises(self) -> None:
        with pytest.raises(LenzWebhookSignatureError):
            verify_signature(b"{}", "", SECRET)

    def test_empty_secret_raises(self) -> None:
        with pytest.raises(ValueError):
            verify_signature(b"{}", "sha256=abc", "")

    def test_str_body_rejected(self) -> None:
        with pytest.raises(LenzWebhookSignatureError):
            verify_signature("{}", "sha256=abc", SECRET)  # type: ignore[arg-type]


class TestLenzWebhooks:
    def test_constructor_requires_non_empty_secret(self) -> None:
        with pytest.raises(ValueError):
            LenzWebhooks(secret="")

    def test_parse_review_completed_event(self) -> None:
        body = _payload(
            "review.completed",
            review_id="rev_1",
            status="completed",
            review={
                "review_id": "rev_1",
                "status": "completed",
                "result": "issues_found",
                "findings": [
                    {
                        "index": 0,
                        "verifier": "fact",
                        "status": "completed",
                        "triage": "fix",
                        "verdict": "Contradicted",
                        "confidence": "high",
                        "statement": "Sharks don't get cancer.",
                    }
                ],
            },
        )
        wh = LenzWebhooks(secret=SECRET)
        event = wh.parse(body, {"X-Lenz-Signature": _sign(body)})
        assert isinstance(event, ReviewEvent)
        assert event.review_id == "rev_1"
        assert event.event_id == "evt_123"
        assert event.review is not None
        assert event.review.result == "issues_found"
        assert event.review.findings[0].verdict == "Contradicted"

    def test_parse_review_continuation_event(self) -> None:
        body = _payload(
            "review.continuation.completed",
            review_id="rev_1",
            run_id="run_2",
            status="completed",
            continuation={
                "run_id": "run_2",
                "status": "completed",
                "progress": {"total": 2, "completed": 2, "failed": 0, "remaining": 0},
                "credits": {"charged": 2},
            },
            review={"review_id": "rev_1", "status": "completed", "result": "clean", "findings": []},
        )
        wh = LenzWebhooks(secret=SECRET)
        event = wh.parse(body, {"X-Lenz-Signature": _sign(body)})
        assert isinstance(event, ReviewContinuationEvent)
        assert (event.review_id, event.run_id, event.status) == ("rev_1", "run_2", "completed")
        assert event.continuation is not None and event.continuation.progress.completed == 2

    def test_parse_check_completed_event(self) -> None:
        body = _payload(
            "check.completed",
            check_id="chk_1",
            status="completed",
            check={
                "check_id": "chk_1",
                "verifier": "fact",
                "status": "completed",
                "result": "clean",
                "findings": [
                    {
                        "index": 0,
                        "verifier": "fact",
                        "status": "completed",
                        "triage": "ok",
                        "verdict": "Supported",
                        "confidence": "high",
                        "statement": "Water boils at 100 C at sea level.",
                    }
                ],
            },
        )
        wh = LenzWebhooks(secret=SECRET)
        event = wh.parse(body, {"X-Lenz-Signature": _sign(body)})
        assert isinstance(event, CheckEvent)
        assert event.check_id == "chk_1"
        assert event.check is not None
        assert event.check.findings[0].verdict == "Supported"

    def test_tampered_body_raises_with_clear_message(self) -> None:
        body = _payload("review.completed")
        wh = LenzWebhooks(secret=SECRET)
        with pytest.raises(LenzWebhookSignatureError) as ei:
            wh.parse(body + b"x", {"X-Lenz-Signature": _sign(body)})
        assert "mismatch" in str(ei.value).lower()

    def test_missing_signature_header_raises(self) -> None:
        body = _payload("review.completed")
        wh = LenzWebhooks(secret=SECRET)
        with pytest.raises(LenzWebhookSignatureError):
            wh.parse(body, {})

    def test_old_delivered_at_outside_replay_window_raises(self) -> None:
        old_ts = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
        body = json.dumps({"event": "review.completed", "review_id": "rev_1", "delivered_at": old_ts}).encode()
        wh = LenzWebhooks(secret=SECRET, replay_window_seconds=300)
        with pytest.raises(LenzWebhookSignatureError) as ei:
            wh.parse(body, {"X-Lenz-Signature": _sign(body)})
        assert "replay" in str(ei.value).lower()

    def test_unknown_event_returns_generic_event(self) -> None:
        body = _payload("review.future_event")
        wh = LenzWebhooks(secret=SECRET)
        event = wh.parse(body, {"X-Lenz-Signature": _sign(body)})
        assert type(event) is WebhookEvent
        assert event.event == "review.future_event"

    def test_malformed_json_body_raises_signature_error(self) -> None:
        body = b"not json {"
        wh = LenzWebhooks(secret=SECRET)
        with pytest.raises(LenzWebhookSignatureError):
            wh.parse(body, {"X-Lenz-Signature": _sign(body)})

    def test_non_object_json_raises_signature_error(self) -> None:
        body = b"[1, 2, 3]"
        wh = LenzWebhooks(secret=SECRET)
        with pytest.raises(LenzWebhookSignatureError):
            wh.parse(body, {"X-Lenz-Signature": _sign(body)})

    def test_lowercase_header_lookup(self) -> None:
        body = _payload("review.completed", review_id="rev_1", status="completed")
        wh = LenzWebhooks(secret=SECRET)
        event = wh.parse(body, {"x-lenz-signature": _sign(body)})
        assert isinstance(event, ReviewEvent)

    def test_parse_webhook_rejects_non_object(self) -> None:
        with pytest.raises(ValueError):
            parse_webhook("[1, 2]")


class TestCertificateEvents:
    def test_certificate_timestamped(self) -> None:
        event = parse_webhook(
            {
                "event": "certificate.timestamped",
                "event_id": "evt_ct1",
                "certificate_id": "cert_9f2c",
                "review_id": "rev_1",
                "check_id": "chk_1",
                "status": "completed",
                "coverage": {
                    "status": "covered",
                    "reasons": [],
                    "certificate_id": "cert_9f2c",
                    "certificate_url": "https://lenz.io/certificate/cert_9f2c",
                    "cap": 10000,
                },
            }
        )
        assert isinstance(event, CertificateTimestamped)
        assert event.certificate_id == "cert_9f2c"
        assert event.review_id == "rev_1"
        assert event.check_id == "chk_1"
        assert event.coverage["cap"] == 10000

    def test_certificate_withdrawn(self) -> None:
        event = parse_webhook(
            {
                "event": "certificate.withdrawn",
                "certificate_id": "cert_9f2c",
                "status": "withdrawn",
                "coverage": {"status": "uncovered", "reasons": ["withdrawn"]},
            }
        )
        assert isinstance(event, CertificateWithdrawn)
        assert event.certificate_id == "cert_9f2c"
        assert event.coverage["reasons"] == ["withdrawn"]
