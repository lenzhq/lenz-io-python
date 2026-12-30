"""Webhook signature verification + typed event parsing for canonical ``2027-02-01`` events.

Supported event families:

* ``review.completed`` / ``review.failed`` / ``review.cancelled`` -> :class:`ReviewEvent`
* ``review.continuation.completed`` / ``review.continuation.failed`` /
  ``review.continuation.cancelled`` -> :class:`ReviewContinuationEvent`
* ``check.completed`` / ``check.failed`` / ``check.cancelled`` -> :class:`CheckEvent`
* ``certificate.timestamped`` -> :class:`CertificateTimestamped`
* ``certificate.withdrawn`` -> :class:`CertificateWithdrawn`
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .errors import LenzUsageError, LenzWebhookSignatureError
from .models import Check, ReviewContinuation, ReviewFull

SIGNATURE_HEADER = "X-Lenz-Signature"
SIGNATURE_PREFIX = "sha256="
DEFAULT_REPLAY_WINDOW_SECONDS = 300


def _sign(body: bytes, secret: str) -> str:
    """HMAC-SHA256 over the raw bytes; hex-encoded."""
    mac = hmac.new(secret.encode("utf-8"), body, hashlib.sha256)
    return f"{SIGNATURE_PREFIX}{mac.hexdigest()}"


def verify_signature(raw_body: bytes, signature: str, secret: str) -> bool:
    """Return ``True`` if ``signature`` is valid for ``raw_body``; raise otherwise."""
    if not secret:
        raise LenzUsageError(
            "verify_signature requires a non-empty secret. Get it from /api-credentials.",
            code="invalid_argument",
            param="secret",
        )
    if not signature:
        raise LenzWebhookSignatureError(
            message="Missing webhook signature",
            cause=f"No {SIGNATURE_HEADER} header on the request.",
            fix="Inspect the webhook delivery in /api-credentials to confirm the secret is set.",
            doc_url="https://lenz.io/docs/webhooks",
        )
    if not isinstance(raw_body, (bytes, bytearray)):
        raise LenzWebhookSignatureError(
            message="raw_body must be bytes",
            cause="Pass the raw request body, not a string. Decoding may have already mangled it.",
            fix="Use request.body (Flask) / req.rawBody (Express) / req.body_bytes equivalent.",
            doc_url="https://lenz.io/docs/webhooks",
        )

    expected = _sign(bytes(raw_body), secret)
    if not hmac.compare_digest(expected, signature):
        raise LenzWebhookSignatureError(
            message="Webhook signature mismatch",
            cause="HMAC of the raw body using your secret does not match X-Lenz-Signature.",
            fix="Verify the secret in /api-credentials matches the one you configured here.",
            doc_url="https://lenz.io/docs/webhooks",
        )
    return True


# ── Typed events ─────────────────────────────────────────────────────────


@dataclass
class WebhookEvent:
    """Base class. Use ``isinstance`` to discriminate the union."""

    event: str
    event_id: str = ""
    attempt: int = 1
    delivered_at: str = ""
    status: str = ""
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class _CertificateEvent(WebhookEvent):
    """Shared base for ``certificate.timestamped`` and ``certificate.withdrawn``."""

    coverage: dict[str, Any] = field(default_factory=dict)

    @property
    def certificate_id(self) -> str | None:
        val = self.raw.get("certificate_id")
        if isinstance(val, str) and val:
            return val
        cov_val = self.coverage.get("certificate_id") if isinstance(self.coverage, dict) else None
        return cov_val if isinstance(cov_val, str) and cov_val else None

    @property
    def check_id(self) -> str | None:
        val = self.raw.get("check_id")
        return val if isinstance(val, str) and val else None

    @property
    def review_id(self) -> str | None:
        val = self.raw.get("review_id")
        return val if isinstance(val, str) and val else None


@dataclass
class CertificateTimestamped(_CertificateEvent):
    """``event=certificate.timestamped`` — the qualified timestamp landed."""


@dataclass
class CertificateWithdrawn(_CertificateEvent):
    """``event=certificate.withdrawn`` — a warranted verdict was withdrawn."""


@dataclass
class ReviewEvent(WebhookEvent):
    """``event=review.completed``, ``review.failed`` or ``review.cancelled``."""

    review_id: str = ""
    review: ReviewFull | None = None


REVIEW_CONTINUATION_EVENTS: tuple[str, ...] = (
    "review.continuation.completed",
    "review.continuation.failed",
    "review.continuation.cancelled",
)


@dataclass
class ReviewContinuationWebhookPayload(WebhookEvent):
    """``event=review.continuation.completed``, ``review.continuation.failed``, or
    ``review.continuation.cancelled``."""

    review_id: str = ""
    run_id: str = ""
    continuation: ReviewContinuation | None = None
    review: ReviewFull | None = None


ReviewContinuationEvent = ReviewContinuationWebhookPayload


@dataclass
class CheckWebhookPayload(WebhookEvent):
    """``event=check.completed``, ``check.failed``, or ``check.cancelled``."""

    check_id: str = ""
    check: Check | None = None


CheckEvent = CheckWebhookPayload


def _build_event(raw: dict[str, Any]) -> WebhookEvent:
    event = str(raw.get("event") or "")
    event_id = str(raw.get("event_id") or "")
    try:
        attempt = int(raw.get("attempt") or 1)
    except (TypeError, ValueError):
        attempt = 1
    delivered_at = str(raw.get("delivered_at") or "")
    status = str(raw.get("status") or "")

    if event in ("certificate.timestamped", "certificate.withdrawn"):
        raw_cov = raw.get("coverage")
        cov: dict[str, Any] = raw_cov if isinstance(raw_cov, dict) else {}
        cls = CertificateTimestamped if event == "certificate.timestamped" else CertificateWithdrawn
        return cls(
            event=event,
            event_id=event_id,
            attempt=attempt,
            delivered_at=delivered_at,
            status=status,
            raw=raw,
            coverage=cov,
        )
    if event in ("review.completed", "review.failed", "review.cancelled"):
        body = raw.get("review")
        try:
            review = ReviewFull.model_validate(body) if isinstance(body, dict) else None
        except ValueError:
            review = None
        resolved_review_id = str(raw.get("review_id") or (review.review_id if review is not None else "") or "")
        return ReviewEvent(
            event=event,
            event_id=event_id,
            attempt=attempt,
            delivered_at=delivered_at,
            status=status,
            raw=raw,
            review_id=resolved_review_id,
            review=review,
        )
    if event in REVIEW_CONTINUATION_EVENTS:
        body = raw.get("review")
        try:
            review = ReviewFull.model_validate(body) if isinstance(body, dict) else None
        except ValueError:
            review = None
        cont_body = raw.get("continuation")
        try:
            continuation = ReviewContinuation.model_validate(cont_body) if isinstance(cont_body, dict) else None
        except ValueError:
            continuation = None
        resolved_review_id = str(raw.get("review_id") or (review.review_id if review is not None else "") or "")
        resolved_run_id = str(raw.get("run_id") or (continuation.run_id if continuation is not None else "") or "")
        return ReviewContinuationWebhookPayload(
            event=event,
            event_id=event_id,
            attempt=attempt,
            delivered_at=delivered_at,
            status=status,
            raw=raw,
            review_id=resolved_review_id,
            run_id=resolved_run_id,
            continuation=continuation,
            review=review,
        )
    if event in ("check.completed", "check.failed", "check.cancelled"):
        body = raw.get("check")
        try:
            check_obj = Check.model_validate(body) if isinstance(body, dict) else None
        except ValueError:
            check_obj = None
        nested_id = check_obj.check_id if check_obj is not None else ""
        resolved_check_id = str(raw.get("check_id") or nested_id or "")
        return CheckWebhookPayload(
            event=event,
            event_id=event_id,
            attempt=attempt,
            delivered_at=delivered_at,
            status=status,
            raw=raw,
            check_id=resolved_check_id,
            check=check_obj,
        )
    return WebhookEvent(
        event=event,
        event_id=event_id,
        attempt=attempt,
        delivered_at=delivered_at,
        status=status,
        raw=raw,
    )


def parse_webhook(body: bytes | str | dict[str, Any]) -> WebhookEvent:
    """Parse a webhook body into its typed event without checking the signature."""
    if isinstance(body, dict):
        payload: Any = body
    else:
        payload = json.loads(body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else body)
    if not isinstance(payload, dict):
        raise LenzUsageError(
            f"A webhook body is a JSON object, got {type(payload).__name__}.", code="invalid_argument", param="body"
        )
    return _build_event(payload)


class LenzWebhooks:
    """Stateful handler bound to a single webhook signing secret."""

    def __init__(
        self,
        *,
        secret: str,
        replay_window_seconds: int = DEFAULT_REPLAY_WINDOW_SECONDS,
    ) -> None:
        if not secret:
            raise LenzUsageError(
                "LenzWebhooks requires a non-empty secret. Get it from /api-credentials.",
                code="invalid_option",
                param="secret",
            )
        self._secret = secret
        self._replay_window = replay_window_seconds

    def parse(self, raw_body: bytes, headers: dict[str, str] | Any) -> WebhookEvent:
        """Verify signature + timestamp + deserialise into a typed event."""
        sig = self._lookup_header(headers, SIGNATURE_HEADER)
        verify_signature(raw_body, sig, self._secret)

        try:
            payload = json.loads(raw_body.decode("utf-8") if isinstance(raw_body, (bytes, bytearray)) else raw_body)
        except (json.JSONDecodeError, ValueError, UnicodeDecodeError) as exc:
            raise LenzWebhookSignatureError(
                message="Webhook body is not valid JSON",
                cause=str(exc),
                fix=(
                    "The signature verified but the body is malformed. "
                    "Check your reverse proxy isn't rewriting payloads."
                ),
                doc_url="https://lenz.io/docs/webhooks",
            ) from exc

        if not isinstance(payload, dict):
            raise LenzWebhookSignatureError(
                message="Webhook body must be a JSON object",
                cause=f"Got {type(payload).__name__}.",
                fix="Confirm the request comes from Lenz; an upstream proxy may be wrapping the body.",
                doc_url="https://lenz.io/docs/webhooks",
            )

        self._check_replay(payload)
        return _build_event(payload)

    @staticmethod
    def _lookup_header(headers: Any, name: str) -> str:
        if headers is None:
            return ""
        for key in (name, name.lower(), name.replace("-", "_").upper()):
            try:
                value = headers.get(key) if hasattr(headers, "get") else None
            except Exception:
                value = None
            if value:
                return str(value)
        return ""

    def _check_replay(self, payload: dict[str, Any]) -> None:
        raw_ts = payload.get("delivered_at")
        if not raw_ts:
            return
        try:
            ts = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - ts).total_seconds()
        if age > self._replay_window:
            raise LenzWebhookSignatureError(
                message="Webhook delivered_at is outside the replay window",
                cause=f"Payload is {int(age)}s old; window is {self._replay_window}s.",
                fix=(
                    "Confirm your server clock is in sync; raise replay_window_seconds "
                    "if you intentionally batch deliveries."
                ),
                doc_url="https://lenz.io/docs/webhooks",
            )


__all__ = [
    "REVIEW_CONTINUATION_EVENTS",
    "SIGNATURE_HEADER",
    "CertificateTimestamped",
    "CertificateWithdrawn",
    "CheckEvent",
    "CheckWebhookPayload",
    "LenzWebhooks",
    "ReviewContinuationEvent",
    "ReviewContinuationWebhookPayload",
    "ReviewEvent",
    "WebhookEvent",
    "parse_webhook",
    "verify_signature",
]
