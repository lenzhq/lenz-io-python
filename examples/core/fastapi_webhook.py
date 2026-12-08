# mypy: allow-untyped-decorators
"""Receive Lenz webhook events in a FastAPI app.

Lenz POSTs HMAC-signed payloads to your ``webhook_url`` when a review, check,
verification, or citation check terminates, or when a warranty certificate's
qualified timestamp lands. This handler verifies the signature, parses the
payload into a typed event, and dispatches per event type.

Run:
    pip install fastapi uvicorn
    export LENZ_WEBHOOK_SECRET=whsec_...
    uvicorn examples.core.fastapi_webhook:app --host 0.0.0.0 --port 8000

Then point your Lenz API key's webhook URL at https://<your-host>/lenz-webhook
on the /api-credentials page, or pass ``webhook_url=...`` on individual
``review()`` or ``check()`` calls.
"""

from __future__ import annotations

import logging
import os

from fastapi import FastAPI, HTTPException, Request

from lenz_io import (
    CertificateTimestamped,
    CheckEvent,
    CitecheckEvent,
    LenzWebhooks,
    LenzWebhookSignatureError,
    ReviewEvent,
    VerificationCancelled,
    VerificationCompleted,
    VerificationFailed,
    VerificationNeedsInput,
)

logger = logging.getLogger("lenz-webhook")
logging.basicConfig(level=logging.INFO)

app = FastAPI()
webhooks = LenzWebhooks(secret=os.environ["LENZ_WEBHOOK_SECRET"])


@app.post("/lenz-webhook")
async def lenz_webhook(request: Request) -> dict[str, str]:
    raw_body = await request.body()  # MUST be raw bytes for signature verification
    try:
        event = webhooks.parse(raw_body, headers=dict(request.headers))
    except LenzWebhookSignatureError as exc:
        logger.warning("Rejected webhook: %s", exc.message)
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # A delivery can be retried: deduplicate on event.event_id (stable across
    # attempts) before acting on it.
    if isinstance(event, ReviewEvent):
        # review.completed / review.failed / review.cancelled
        if event.review is not None:
            issues = [f for f in event.review.findings if f.triage in ("fix", "review")]
            logger.info(
                "Review %s %s: result %s, %d issue(s)",
                event.review_id,
                event.status,
                event.review.result,
                len(issues),
            )
    elif isinstance(event, CheckEvent):
        # check.completed / check.failed / check.cancelled
        if event.check is not None:
            issues = [f for f in event.check.findings if f.triage in ("fix", "review")]
            logger.info(
                "Check %s %s: result %s, %d issue(s)",
                event.check_id,
                event.status,
                event.check.result,
                len(issues),
            )
    elif isinstance(event, CertificateTimestamped):
        # The qualified timestamp landed; warranty cover is in force.
        logger.info(
            "Certificate timestamped for %s: %s",
            event.verification_id,
            event.coverage.get("certificate_url"),
        )
    elif isinstance(event, VerificationCompleted):
        result = event.verification.result if event.verification else None
        if result is not None:
            logger.info(
                "Completed: %s -> %s (lenz_score %s, confidence %s)",
                result.verification_id,
                result.verdict,
                result.lenz_score,
                result.confidence,
            )
    elif isinstance(event, VerificationNeedsInput):
        logger.info("Needs input on %s: %s", event.task_id, [c.claim for c in event.claims])
    elif isinstance(event, VerificationFailed):
        failure = event.failure
        logger.warning("Verification failed: %s (%s)", event.task_id, failure.code if failure else "unknown")
    elif isinstance(event, VerificationCancelled):
        logger.info("Verification cancelled: %s", event.task_id)
    elif isinstance(event, CitecheckEvent):
        if event.citecheck is not None:
            logger.info(
                "Citation check %s %s: result %s, %d issue(s)",
                event.citecheck_id,
                event.status,
                event.citecheck.result,
                len(event.citecheck.citation_issues),
            )
    else:
        logger.info("Unhandled webhook event: %s", event.event)

    # Always return 2xx fast. Lenz expects an ack within 5s; otherwise the
    # delivery retries at 10s / 60s / 600s (4 attempts total).
    return {"received": "ok"}
