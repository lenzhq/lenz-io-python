"""Webhook signature verification + typed event parsing.

The Lenz Public API delivers verification lifecycle events as
HMAC-SHA256-signed JSON POSTs to a customer-supplied ``webhook_url``.
This module exposes:

* ``LenzWebhooks(secret).parse(raw_body, headers) -> WebhookEvent`` —
  the framework-agnostic high-level entry point. Verifies the signature,
  checks the timestamp replay window, deserialises the payload into a
  typed event union, and returns it.

* ``verify_signature(raw_body, signature, secret) -> True`` — low-level
  escape hatch for callers who want only the signature check.

Server-side signing lives in ``lenz/api/webhook_signing.py`` in the main
Lenz repo; both sides MUST produce byte-identical signatures. Contract
tests on the SDK side pin this against a known-good payload.

Replay protection: the signed payload includes ``delivered_at`` (ISO
8601). ``LenzWebhooks.parse`` rejects payloads older than
``replay_window_seconds`` (default 300s / 5 minutes).

Customers MUST register the same secret with us via the
``/api-credentials`` page. Rotating the secret on Lenz's side invalidates
old deliveries.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError

from .errors import LenzUsageError, LenzWebhookSignatureError
from .models import (
    CandidateClaim,
    Check,
    Citecheck,
    FailureBlock,
    ReviewContinuation,
    ReviewFull,
    TaskStatus,
    _fill_modified_at,
    _new_code,
    _old_code,
    _verification_failure,
)

SIGNATURE_HEADER = "X-Lenz-Signature"
SIGNATURE_PREFIX = "sha256="
DEFAULT_REPLAY_WINDOW_SECONDS = 300


def _sign(body: bytes, secret: str) -> str:
    """HMAC-SHA256 over the raw bytes; hex-encoded.

    Must match ``lenz/api/webhook_signing.py:sign`` server-side, byte
    for byte. Do not pre-process ``body`` here (no trimming, no encoding
    conversion) — the server signs the bytes it sent.
    """
    mac = hmac.new(secret.encode("utf-8"), body, hashlib.sha256)
    return f"{SIGNATURE_PREFIX}{mac.hexdigest()}"


def verify_signature(raw_body: bytes, signature: str, secret: str) -> bool:
    """Return ``True`` if ``signature`` is valid for ``raw_body``; raise otherwise.

    Returns rather than raising on success makes ``if verify_signature(...)``
    idioms work; the raise-on-bad path means a silent ``False`` can't
    accidentally pass through.

    An empty ``secret`` raises ``ValueError``, as ``LenzWebhooks(secret="")``
    does: a body signed with the empty key proves nothing.
    """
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
    task_id: str
    attempt: int = 1
    delivered_at: str = ""
    verification_id: str | None = None
    batch_id: str | None = None
    status: str = ""
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def event_id(self) -> str:
        """The same on every delivery attempt of one event: deduplicate on it.
        ``""`` when the payload carries none (the original ``verification.*``
        and ``certificate.*`` payloads)."""
        value = self.raw.get("event_id")
        return value if isinstance(value, str) else ""


#: The run status each ``verification.*`` event reports.
_EVENT_STATUS = {
    "verification.completed": "completed",
    "verification.failed": "failed",
    "verification.cancelled": "cancelled",
    "verification.needs_input": "needs_input",
}


def _status_envelope(event: WebhookEvent) -> TaskStatus | None:
    """The verification of a ``verification.*`` event as ``client.get_status``
    returns it: the newer payload's ``verification``, else one built from the
    original flat fields. ``None`` when the payload cannot be read as one,
    or its status is not the event's (``completed`` / ``failed`` /
    ``cancelled`` / ``needs_input``)."""
    raw = event.raw
    nested = raw.get("verification")
    body: dict[str, Any]
    if isinstance(nested, dict):
        # A ``null`` reads as the field left out (``hint: null`` on a pause).
        body = {k: v for k, v in nested.items() if v is not None}
        # Never presented as this event's kind when it says it is another
        # (a ``verification.completed`` carrying a failed run).
        if body.get("status") != _EVENT_STATUS.get(event.event):
            return None
    elif event.event == "verification.completed":
        body = {"status": "completed", "task_id": raw.get("task_id") or ""}
        if raw.get("result") is not None:
            body["result"] = raw["result"]
    elif event.event == "verification.failed":
        error = raw.get("error")
        failure: dict[str, Any] = {
            "code": _new_code(error) if isinstance(error, str) else "",
            # The original payload's ``error`` is the code, never a sentence.
            "detail": None,
            "failure_class": raw.get("failure_class"),
            "retryable": raw.get("retryable") if isinstance(raw.get("retryable"), bool) else None,
        }
        body = {
            "status": "failed",
            "task_id": raw.get("task_id") or "",
            "error": "",
            "failure_reason": error if isinstance(error, str) else "",
            "failure": failure,
        }
    elif event.event == "verification.cancelled":
        body = {"status": "cancelled", "task_id": raw.get("task_id") or ""}
    elif event.event == "verification.needs_input":
        needs_input = raw.get("needs_input")
        given = needs_input if isinstance(needs_input, dict) else {}
        body = {"status": "needs_input", "task_id": raw.get("task_id") or ""}
        body.update({k: v for k, v in given.items() if v is not None})
    else:
        return None
    if isinstance(body.get("result"), dict):
        # A key the payload left out reads as ``event.result`` reads it (the
        # original payload's default: ``visibility`` "private", ``depth``
        # "standard", ``created_at`` "", ...), never the model's own default.
        body["result"] = _original_result(body["result"])
    try:
        return TaskStatus.model_validate(body)
    except ValidationError:
        return None


@dataclass
class VerificationCompleted(WebhookEvent):
    """``event=verification.completed`` — the pipeline produced a verdict.

    Read :attr:`verification`: the verification as ``client.get_status``
    returns it, the verdict under ``verification.result`` (a typed
    :class:`Verification`). ``result`` (the original payload's flat dict) is
    deprecated and kept.
    """

    result: dict[str, Any] = field(default_factory=dict)

    @property
    def verification(self) -> TaskStatus | None:
        """The verification as ``client.get_status`` returns it, from either
        payload shape: ``status``, ``task_id`` and ``result`` (the verdict,
        a typed :class:`Verification`; ``None`` when the payload carried
        none). ``None`` when the payload cannot be read as one. Since 3.0."""
        return _status_envelope(self)


@dataclass
class VerificationFailed(WebhookEvent):
    """``event=verification.failed`` — the pipeline terminated without a verdict.

    ``failure_class`` is WHY (closed set — ``upstream_unavailable`` |
    ``invalid_input`` | ``cancelled`` | ``internal``; a check that found no
    public record completes as ``"No Public Record"``, it does not fail);
    ``retryable`` is the derived signal (true iff
    ``upstream_unavailable``). Both default when an older server omits them.
    """

    error: str = ""
    failure_class: str = ""
    retryable: bool | None = None

    @property
    def verification(self) -> TaskStatus | None:
        """The verification as ``client.get_status`` returns it, from either
        payload shape: ``status``, ``task_id`` and ``failure``. ``None`` when
        the payload cannot be read as one. Since 3.0."""
        return _status_envelope(self)

    @property
    def failure(self) -> FailureBlock | None:
        """Why the run failed, from either payload shape: ``code`` (the cause,
        ``no_checkable_claim`` where ``error`` reads ``not_a_claim``),
        ``detail`` (one sentence, newer payloads only), ``failure_class``,
        ``retryable``, ``hint`` and ``docs_url``. ``None`` when the payload
        names no cause."""
        body = self.raw.get("verification")
        block = body.get("failure") if isinstance(body, dict) else None
        if not isinstance(block, dict):
            if not (self.error or self.failure_class):
                return None
            block = {"failure_reason": self.error, "failure_class": self.failure_class, "retryable": self.retryable}
        try:
            return FailureBlock.model_validate(_verification_failure(block))
        except ValidationError:
            return None


@dataclass
class VerificationCancelled(WebhookEvent):
    """``event=verification.cancelled`` — the verification was cancelled (from
    the website, or by another process) before it finished.

    Sent only for work submitted with API version 2026-10-11 (this SDK's);
    work submitted by an older client reports a cancellation as
    ``verification.failed`` with ``failure_class`` ``cancelled``
    (:class:`VerificationFailed`). Nothing was charged. Read
    :attr:`verification`: ``status`` is ``"cancelled"``.
    """

    @property
    def verification(self) -> TaskStatus | None:
        """The verification as ``client.get_status`` returns it: ``status``
        (``"cancelled"``) and ``task_id``. ``None`` when the payload cannot be
        read as one."""
        return _status_envelope(self)


@dataclass
class VerificationNeedsInput(WebhookEvent):
    """``event=verification.needs_input`` — pipeline paused for caller input.

    Resolve by calling ``client.select(task_id, ...)``. Then a new
    pipeline run produces a ``verification.completed`` (or another
    ``needs_input``) event.

    ``hint`` is one sentence on what was unclear and how to resolve it
    (``needs_input["hint"]`` on the wire); ``""`` when an older server omits
    it.
    """

    needs_input: dict[str, Any] = field(default_factory=dict)
    hint: str = ""

    @property
    def verification(self) -> TaskStatus | None:
        """The verification as ``client.get_status`` returns it, from either
        payload shape: ``status``, ``task_id``, ``reason``, ``claims`` and
        ``hint``. ``None`` when the payload cannot be read as one. Since 3.0."""
        return _status_envelope(self)

    @property
    def reason(self) -> str:
        """Why the run paused (``multi_claim``)."""
        value = self.needs_input.get("reason") if isinstance(self.needs_input, dict) else None
        return value if isinstance(value, str) else ""

    @property
    def claims(self) -> list[CandidateClaim]:
        """The options to pick from, each with ``claim``. An
        option that cannot be read is left out, never raised on."""
        options = self.needs_input.get("claims") if isinstance(self.needs_input, dict) else None
        out = []
        for option in options or []:
            if not isinstance(option, dict):
                continue
            try:
                out.append(CandidateClaim.model_validate({k: v for k, v in option.items() if v is not None}))
            except ValidationError:
                continue
        return out


@dataclass
class _CertificateEvent(WebhookEvent):
    """Shared base for ``certificate.timestamped`` and ``certificate.withdrawn``."""

    coverage: dict[str, Any] = field(default_factory=dict)

    @property
    def certificate_id(self) -> str | None:
        """Top-level ``certificate_id``, falling back to ``coverage["certificate_id"]``."""
        val = self.raw.get("certificate_id")
        if isinstance(val, str) and val:
            return val
        cov_val = self.coverage.get("certificate_id") if isinstance(self.coverage, dict) else None
        return cov_val if isinstance(cov_val, str) and cov_val else None

    @property
    def check_id(self) -> str | None:
        """Originating ``/check`` id when the certificate came from a check run; ``None`` otherwise."""
        val = self.raw.get("check_id")
        return val if isinstance(val, str) and val else None

    @property
    def review_id(self) -> str | None:
        """Originating ``/review`` id when the certificate came from a review run; ``None`` otherwise."""
        val = self.raw.get("review_id")
        return val if isinstance(val, str) and val else None


@dataclass
class CertificateTimestamped(_CertificateEvent):
    """``event=certificate.timestamped`` — the qualified timestamp landed.

    **This is the event to publish on, not ``verification.completed``.** The
    warranty requires the certificate's timestamp to PRECEDE what you publish
    or send, so a pipeline that publishes on `completed` races the anchor and
    can put the statement out before cover exists. `completed` says a verdict
    was produced; this says the qualified timestamp is in hand and cover is in
    force.

    Carries ``coverage`` INSTEAD of ``result``: the event reports that a
    timestamp landed, not that a verdict was produced, so ``result`` is null
    on this event and reading it will not give you the verification.
    """


@dataclass
class CertificateWithdrawn(_CertificateEvent):
    """``event=certificate.withdrawn`` — a warranted verdict was withdrawn.

    Cover ends for subsequent publication behind this certificate; reliance that
    already happened before withdrawal notice remains governed by the warranty
    terms. Carries ``coverage`` (with ``status`` ``"uncovered"`` and ``reasons``
    containing ``"withdrawn"``), top-level ``certificate_id``, and originating
    ``review_id`` / ``check_id`` when applicable.
    """


@dataclass
class ReviewEvent(WebhookEvent):
    """``event=review.completed``, ``review.failed`` or ``review.cancelled`` —
    a review ended.

    ``review`` is the final review (the same body ``get_review`` returns),
    or ``None`` if it could not be parsed (``raw["review"]`` still has it).
    ``status`` is ``completed``, ``failed`` or ``cancelled``; read
    ``review.outcome`` and ``review.issues``. ``review.cancelled`` is sent
    only for work submitted with API version 2026-10-11; an older client's
    cancelled review arrives as ``review.failed``.

    Deduplicate on ``event_id``: it is the same on every delivery attempt of
    one event, while ``attempt`` counts up. ``task_id`` identifies the
    delivery and cannot be polled on ``/verify/status``; the newer payload
    shape leaves it out (it then reads ``review_id``). The verifications a
    review runs send no ``verification.*`` events of their own.
    """

    event_id: str = ""
    review_id: str = ""
    review: ReviewFull | None = None


REVIEW_CONTINUATION_EVENTS: tuple[str, ...] = (
    "review.continuation.completed",
    "review.continuation.failed",
    "review.continuation.cancelled",
)


@dataclass
class ReviewContinuationWebhookPayload(WebhookEvent):
    """``event=review.continuation.completed``, ``review.continuation.failed``
    or ``review.continuation.cancelled`` — a continuation of a review ended.

    ``status`` is ``completed``, ``failed`` or ``cancelled``, and describes the
    continuation rather than the review. ``run_id`` identifies the run,
    ``continuation`` carries its progress, credits and any failure, and
    ``review`` is the full review with the new results in ``findings``.

    Deduplicate on ``event_id``: it is the same on every delivery attempt of
    one event.
    """

    event_id: str = ""
    review_id: str = ""
    run_id: str = ""
    continuation: ReviewContinuation | None = None
    review: ReviewFull | None = None


ReviewContinuationEvent = ReviewContinuationWebhookPayload


@dataclass
class CitecheckEvent(WebhookEvent):
    """``event=citecheck.completed``, ``citecheck.failed`` or
    ``citecheck.cancelled`` — a citation check ended. ``citecheck.cancelled``
    is sent only for work submitted with API version 2026-10-11; an older
    client's cancelled check arrives as ``citecheck.failed``.

    ``citecheck`` is the final check (the same body ``get_citecheck``
    returns), or ``None`` if it could not be parsed (``raw["citecheck"]``
    still has it). Deduplicate on ``event_id``: it is the same on every
    delivery attempt of one event. ``task_id`` identifies the delivery and
    cannot be polled on ``/verify/status``; the newer payload shape leaves it
    out (it then reads ``citecheck_id``).
    """

    event_id: str = ""
    citecheck_id: str = ""
    citecheck: Citecheck | None = None


@dataclass
class CheckWebhookPayload(WebhookEvent):
    """``event=check.completed``, ``check.failed`` or ``check.cancelled`` —
    a check ended.

    ``check`` is the final check (the same body ``get_check`` returns),
    or ``None`` if it could not be parsed (``raw["check"]`` still has it).
    Deduplicate on ``event_id``. ``task_id`` reads ``check_id`` when the
    payload carries no ``task_id``.
    """

    event_id: str = ""
    check_id: str = ""
    check: Check | None = None


CheckEvent = CheckWebhookPayload


#: The original ``verification.completed`` ``result``: every key, in order,
#: with the value it took when the verification left it out. A newer payload
#: sends only the keys it has.
_RESULT_DEFAULTS: tuple[tuple[str, Any], ...] = (
    ("verification_id", ""),
    ("claim", ""),
    ("visibility", "private"),
    ("depth", "standard"),
    ("presumed_intent", ""),
    ("verdict", ""),
    ("confidence", "low"),
    ("lenz_score", None),
    ("key_finding", ""),
    ("executive_summary", ""),
    ("warnings", []),
    ("suggested_rewrite", None),
    ("created_at", ""),
    ("modified_at", None),
    ("sources", []),
    ("audit", None),
    ("language", "en"),
    ("coverage", None),
)
_AUDIT_DEFAULTS: tuple[tuple[str, Any], ...] = (
    ("adjudication_summary", ""),
    ("assessments", []),
    ("debate_pro", None),
    ("debate_con", None),
    ("panel_agreement", ""),
)
_SIDE_DEFAULTS: tuple[tuple[str, Any], ...] = (("role", ""), ("argument", ""), ("rebuttal", ""))


def _with_defaults(value: Any, defaults: tuple[tuple[str, Any], ...]) -> dict[str, Any]:
    """``value`` (a dict, else empty) with every key of ``defaults`` in that
    order, then any key it carries beyond them."""
    given = value if isinstance(value, dict) else {}
    out = {key: given.get(key, copy.deepcopy(default)) for key, default in defaults}
    out.update({k: v for k, v in given.items() if k not in out})
    return out


def _original_result(result: dict[str, Any]) -> dict[str, Any]:
    """A newer payload's ``result`` with the original's keys and defaults
    (``modified_at`` computed from ``completed_at``); keys the original did
    not have (``completed_at``) follow them."""
    out = _with_defaults(_fill_modified_at(result), _RESULT_DEFAULTS)
    audit = _with_defaults(out["audit"], _AUDIT_DEFAULTS)
    audit["debate_pro"] = _with_defaults(audit["debate_pro"], _SIDE_DEFAULTS)
    audit["debate_con"] = _with_defaults(audit["debate_con"], _SIDE_DEFAULTS)
    out["audit"] = audit
    return out


def _original_view(payload: dict[str, Any]) -> dict[str, Any]:
    """The original flat ``verification.*`` fields, for a payload in the newer
    envelope (the polled body nested under ``verification``). Any other
    payload is returned as it is."""
    body = payload.get("verification")
    if not isinstance(body, dict):
        return payload
    view = dict(payload)
    view.setdefault("task_id", body.get("task_id"))
    result = body.get("result")
    if isinstance(result, dict):
        view.setdefault("result", _original_result(result))
        view.setdefault("verification_id", result.get("verification_id"))
    failure = body.get("failure")
    if isinstance(failure, dict):
        view.setdefault("error", _old_code(failure.get("code"), "not_a_claim"))
        view.setdefault("failure_class", failure.get("failure_class"))
        view.setdefault("retryable", failure.get("retryable"))
    if body.get("status") == "needs_input":
        options = [{"text": o.get("claim", o.get("text"))} for o in body.get("claims") or [] if isinstance(o, dict)]
        view.setdefault(
            "needs_input", {"reason": body.get("reason", ""), "claims": options, "hint": body.get("hint", "")}
        )
    view.setdefault("coverage", body.get("coverage") or (result if isinstance(result, dict) else {}).get("coverage"))
    return view


def _build_event(raw: dict[str, Any]) -> WebhookEvent:
    """Discriminate on ``event`` and return the right typed dataclass."""
    payload = _original_view(raw)
    event = str(payload.get("event") or "")
    task_id = str(payload.get("task_id") or "")
    try:
        attempt = int(payload.get("attempt") or 1)
    except (TypeError, ValueError):
        attempt = 1
    delivered_at = str(payload.get("delivered_at") or "")
    verification_id = str(payload["verification_id"]) if payload.get("verification_id") else None
    batch_id = str(payload["batch_id"]) if payload.get("batch_id") else None
    status = str(payload.get("status") or "")
    if event == "verification.completed":
        return VerificationCompleted(
            event=event,
            task_id=task_id,
            attempt=attempt,
            delivered_at=delivered_at,
            verification_id=verification_id,
            batch_id=batch_id,
            status=status,
            raw=raw,
            result=payload.get("result") or {},
        )
    if event == "verification.failed":
        return VerificationFailed(
            event=event,
            task_id=task_id,
            attempt=attempt,
            delivered_at=delivered_at,
            verification_id=verification_id,
            batch_id=batch_id,
            status=status,
            raw=raw,
            error=str(payload.get("error") or ""),
            failure_class=str(payload.get("failure_class") or ""),
            retryable=payload.get("retryable") if isinstance(payload.get("retryable"), bool) else None,
        )
    if event == "verification.cancelled":
        return VerificationCancelled(
            event=event,
            task_id=task_id,
            attempt=attempt,
            delivered_at=delivered_at,
            verification_id=verification_id,
            batch_id=batch_id,
            status=status,
            raw=raw,
        )
    if event == "verification.needs_input":
        needs_input = payload.get("needs_input") or {}
        return VerificationNeedsInput(
            event=event,
            task_id=task_id,
            attempt=attempt,
            delivered_at=delivered_at,
            verification_id=verification_id,
            batch_id=batch_id,
            status=status,
            raw=raw,
            needs_input=needs_input,
            hint=str(needs_input.get("hint") or "") if isinstance(needs_input, dict) else "",
        )
    if event in ("certificate.timestamped", "certificate.withdrawn"):
        raw_cov = payload.get("coverage")
        cov: dict[str, Any] = raw_cov if isinstance(raw_cov, dict) else {}
        cls = CertificateTimestamped if event == "certificate.timestamped" else CertificateWithdrawn
        return cls(
            event=event,
            task_id=task_id,
            attempt=attempt,
            delivered_at=delivered_at,
            verification_id=verification_id,
            batch_id=batch_id,
            status=status,
            raw=raw,
            coverage=cov,
        )
    if event in ("review.completed", "review.failed", "review.cancelled"):
        body = payload.get("review")
        try:
            review = ReviewFull.model_validate(body) if isinstance(body, dict) else None
        except ValueError:
            review = None
        return ReviewEvent(
            event=event,
            # The newer payload carries no delivery ``task_id``: the review's
            # id stands in, so code keyed on ``task_id`` keeps one key per review.
            task_id=task_id if "task_id" in raw else str(payload.get("review_id") or ""),
            attempt=attempt,
            delivered_at=delivered_at,
            verification_id=verification_id,
            batch_id=batch_id,
            status=status,
            raw=raw,
            event_id=str(payload.get("event_id") or ""),
            review_id=str(payload.get("review_id") or ""),
            review=review,
        )
    if event in REVIEW_CONTINUATION_EVENTS:
        body = payload.get("review")
        try:
            review = ReviewFull.model_validate(body) if isinstance(body, dict) else None
        except ValueError:
            review = None
        cont_body = payload.get("continuation")
        try:
            continuation = ReviewContinuation.model_validate(cont_body) if isinstance(cont_body, dict) else None
        except ValueError:
            continuation = None
        resolved_review_id = str(payload.get("review_id") or (review.review_id if review is not None else "") or "")
        resolved_run_id = str(payload.get("run_id") or (continuation.run_id if continuation is not None else "") or "")
        return ReviewContinuationWebhookPayload(
            event=event,
            task_id=task_id if "task_id" in raw else (resolved_run_id or resolved_review_id),
            attempt=attempt,
            delivered_at=delivered_at,
            verification_id=verification_id,
            batch_id=batch_id,
            status=status,
            raw=raw,
            event_id=str(payload.get("event_id") or ""),
            review_id=resolved_review_id,
            run_id=resolved_run_id,
            continuation=continuation,
            review=review,
        )
    if event in ("citecheck.completed", "citecheck.failed", "citecheck.cancelled"):
        body = payload.get("citecheck")
        try:
            check = Citecheck.model_validate(body) if isinstance(body, dict) else None
        except ValueError:
            check = None
        return CitecheckEvent(
            event=event,
            # As on a review: the check's id stands in for the missing ``task_id``.
            task_id=task_id if "task_id" in raw else str(payload.get("citecheck_id") or ""),
            attempt=attempt,
            delivered_at=delivered_at,
            verification_id=verification_id,
            batch_id=batch_id,
            status=status,
            raw=raw,
            event_id=str(payload.get("event_id") or ""),
            citecheck_id=str(payload.get("citecheck_id") or ""),
            citecheck=check,
        )
    if event in ("check.completed", "check.failed", "check.cancelled"):
        body = payload.get("check")
        try:
            check_obj = Check.model_validate(body) if isinstance(body, dict) else None
        except ValueError:
            check_obj = None
        nested_id = check_obj.check_id if check_obj is not None else ""
        resolved_check_id = str(payload.get("check_id") or nested_id or "")
        return CheckWebhookPayload(
            event=event,
            task_id=task_id if "task_id" in raw else resolved_check_id,
            attempt=attempt,
            delivered_at=delivered_at,
            verification_id=verification_id,
            batch_id=batch_id,
            status=status,
            raw=raw,
            event_id=str(payload.get("event_id") or ""),
            check_id=resolved_check_id,
            check=check_obj,
        )
    # Unknown event type — return generic. Future-compatible: ignore events
    # you do not handle rather than failing the delivery.
    return WebhookEvent(
        event=event,
        task_id=task_id,
        attempt=attempt,
        delivered_at=delivered_at,
        verification_id=verification_id,
        batch_id=batch_id,
        status=status,
        raw=raw,
    )


def parse_webhook(body: bytes | str | dict[str, Any]) -> WebhookEvent:
    """Parse a webhook body into its typed event, WITHOUT checking the signature.

    For a body whose signature you have already checked (with
    :func:`verify_signature`), or one you stored. For a request as it arrives,
    use :meth:`LenzWebhooks.parse`, which checks the signature and the replay
    window first.

    Returns a :class:`ReviewEvent` for ``review.completed``, ``review.failed``
    and ``review.cancelled``, a :class:`ReviewContinuationWebhookPayload` for
    ``review.continuation.*`` (``completed``, ``failed``, ``cancelled``), a
    :class:`CitecheckEvent` for ``citecheck.*``, the matching verification
    or certificate event otherwise, and a plain :class:`WebhookEvent` for an
    event type this release does not know. Branch with ``isinstance`` and
    ignore events you do not handle.
    """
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
    """Stateful handler bound to a single webhook signing secret.

    Construct once at boot and reuse across requests:

        webhooks = LenzWebhooks(secret=os.environ["LENZ_WEBHOOK_SECRET"])

        @app.post("/lenz-webhook")
        def receive(req):
            event = webhooks.parse(req.body, req.headers)
            match event:
                case VerificationCompleted(verification_id=vid):
                    ...
                case VerificationNeedsInput(task_id=tid):
                    ...

    The ``replay_window_seconds`` knob is mostly an attack-surface
    decision; defaults to 5 minutes which is generous and matches what
    Stripe / Svix recommend.
    """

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
        """Verify signature + timestamp + deserialise into a typed event.

        ``headers`` can be a plain dict or any mapping that supports
        case-insensitive ``.get`` — covers Flask's ``request.headers``,
        FastAPI's, and stdlib WSGI/ASGI environments.
        """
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

    # ── helpers ──

    @staticmethod
    def _lookup_header(headers: Any, name: str) -> str:
        if headers is None:
            return ""
        # Try the exact case first, then lower-case (most frameworks
        # normalize to lower; some preserve case).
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
            return  # No timestamp on the payload — accept and move on.
        try:
            # ISO 8601 — accept trailing 'Z' (UTC)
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
    "CitecheckEvent",
    "LenzWebhooks",
    "ReviewContinuationEvent",
    "ReviewContinuationWebhookPayload",
    "ReviewEvent",
    "VerificationCancelled",
    "VerificationCompleted",
    "VerificationFailed",
    "VerificationNeedsInput",
    "WebhookEvent",
    "parse_webhook",
    "verify_signature",
]
