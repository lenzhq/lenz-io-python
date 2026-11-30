"""Tests for the ``trace`` field on ``Verification`` and ``ReviewVerification``."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone
from typing import Any

import lenz_io
from lenz_io import (
    LenzWebhooks,
    ReviewFull,
    TraceSource,
    Verification,
    VerificationCompleted,
    VerificationTrace,
)
from lenz_io.models import ReviewVerification

SAMPLE_TRACE: dict[str, Any] = {
    "sources_researched": 14,
    "evidence_count": 6,
    "key_sources": [
        {
            "title": "World Population Prospects 2024",
            "url": "https://population.un.org/wpp/",
            "source_name": "United Nations",
        },
        {
            "title": "Global Demographics Overview",
            "url": "https://data.worldbank.org/indicator/SP.POP.TOTL",
            "source_name": "World Bank",
        },
    ],
    "panel_verdicts": ["True", "True", "Mostly True"],
}


def test_exports() -> None:
    assert "TraceSource" in lenz_io.__all__
    assert "VerificationTrace" in lenz_io.__all__
    assert "TraceSource" in lenz_io.models.__all__
    assert "VerificationTrace" in lenz_io.models.__all__
    assert lenz_io.TraceSource is TraceSource
    assert lenz_io.VerificationTrace is VerificationTrace


def test_verification_parses_trace() -> None:
    v = Verification.model_validate(
        {
            "verification_id": "v_trace_1",
            "claim": "Global population exceeded 8 billion in 2022.",
            "verdict": "True",
            "confidence": "high",
            "lenz_score": 9,
            "trace": SAMPLE_TRACE,
        }
    )
    assert isinstance(v.trace, VerificationTrace)
    assert v.trace.sources_researched == 14
    assert v.trace.evidence_count == 6
    assert len(v.trace.key_sources) == 2
    assert isinstance(v.trace.key_sources[0], TraceSource)
    assert v.trace.key_sources[0].title == "World Population Prospects 2024"
    assert v.trace.key_sources[0].url == "https://population.un.org/wpp/"
    assert v.trace.key_sources[0].source_name == "United Nations"
    assert v.trace.panel_verdicts == ["True", "True", "Mostly True"]
    assert v.trace.raw == SAMPLE_TRACE
    assert v.trace.key_sources[0].raw == SAMPLE_TRACE["key_sources"][0]


def test_verification_trace_defaults_to_none() -> None:
    v_omitted = Verification.model_validate(
        {
            "verification_id": "v_trace_2",
            "claim": "Water boils at 100 degrees Celsius at sea level.",
            "verdict": "True",
            "confidence": "high",
            "lenz_score": 10,
        }
    )
    assert v_omitted.trace is None

    v_null = Verification.model_validate(
        {
            "verification_id": "v_trace_3",
            "claim": "Water boils at 100 degrees Celsius at sea level.",
            "verdict": "True",
            "confidence": "high",
            "lenz_score": 10,
            "trace": None,
        }
    )
    assert v_null.trace is None


def test_trace_models_allow_extra_fields() -> None:
    trace = VerificationTrace.model_validate(
        {
            **SAMPLE_TRACE,
            "future_metric": 42,
            "key_sources": [
                {
                    "title": "Example",
                    "url": "https://example.com",
                    "source_name": "Example",
                    "future_flag": True,
                }
            ],
        }
    )
    assert trace.sources_researched == 14
    assert trace.future_metric == 42  # type: ignore[attr-defined]
    assert trace.key_sources[0].future_flag is True  # type: ignore[attr-defined]


def test_panel_verdicts_tolerates_future_verdict_strings() -> None:
    v = Verification.model_validate(
        {
            "verification_id": "v_trace_future",
            "claim": "Example claim.",
            "verdict": "Unproven",
            "trace": {"panel_verdicts": ["Unproven", "True"]},
        }
    )
    assert v.trace is not None
    assert v.trace.panel_verdicts == ["Unproven", "True"]


def test_review_verification_parses_trace_and_defaults_none() -> None:
    rv_with = ReviewVerification.model_validate(
        {
            "status": "completed",
            "content_status": "available",
            "verification_id": "v_rv_1",
            "verdict": "Mostly True",
            "confidence": "high",
            "lenz_score": 8,
            "trace": SAMPLE_TRACE,
        }
    )
    assert isinstance(rv_with.trace, VerificationTrace)
    assert rv_with.trace.sources_researched == 14
    assert rv_with.trace.evidence_count == 6
    assert len(rv_with.trace.key_sources) == 2
    assert rv_with.trace.panel_verdicts == ["True", "True", "Mostly True"]

    rv_default = ReviewVerification.model_validate(
        {
            "status": "processing",
            "content_status": "available",
            "task_id": "t_1",
        }
    )
    assert rv_default.trace is None

    review = ReviewFull.model_validate(
        {
            "review_id": "rev_1",
            "status": "completed",
            "claims": [
                {
                    "claim": "Global population exceeded 8 billion in 2022.",
                    "verification": {
                        "status": "completed",
                        "content_status": "available",
                        "verification_id": "v_rv_1",
                        "verdict": "True",
                        "confidence": "high",
                        "lenz_score": 9,
                        "trace": SAMPLE_TRACE,
                    },
                }
            ],
        }
    )
    assert review.claims[0].verification is not None
    assert review.claims[0].verification.trace is not None
    assert review.claims[0].verification.trace.sources_researched == 14


def test_webhook_verification_completed_carries_trace() -> None:
    secret = "whsec_test_trace"
    payload = {
        "event": "verification.completed",
        "task_id": "t_wh_1",
        "attempt": 1,
        "delivered_at": datetime.now(timezone.utc).isoformat(),
        "result": {
            "verification_id": "v_wh_1",
            "claim": "Global population exceeded 8 billion in 2022.",
            "verdict": "True",
            "confidence": "high",
            "lenz_score": 9,
            "trace": SAMPLE_TRACE,
        },
    }
    raw_body = json.dumps(payload).encode("utf-8")
    sig = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()

    event = LenzWebhooks(secret=secret).parse(raw_body, {"X-Lenz-Signature": sig})
    assert isinstance(event, VerificationCompleted)
    assert event.verification is not None
    assert event.verification.result is not None
    assert isinstance(event.verification.result.trace, VerificationTrace)
    assert event.verification.result.trace.sources_researched == 14
    assert event.verification.result.trace.evidence_count == 6
    assert event.verification.result.trace.key_sources[1].source_name == "World Bank"
    assert event.verification.result.trace.panel_verdicts == ["True", "True", "Mostly True"]
