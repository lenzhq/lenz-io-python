"""Canonical ``Usage``, ``UsageCredits``, and ``CoverageReason`` model tests."""

from __future__ import annotations

from typing import get_args

from lenz_io import CoverageReason
from lenz_io.models import Usage, UsageCredits, UsageExtract

POOL_PAYLOAD = {
    "plan": "pro",
    "plan_label": "Pro",
    "credits": {
        "total": 1320,
        "used": 140,
        "remaining": 1300,
        "extra": 120,
        "resets_at": "2027-03-01T00:00:00+00:00",
    },
    "costs": {
        "fact": 1,
        "citation": 1,
        "math": 1,
        "visual": 1,
        "logic": 1,
        "reference": 1,
        "extract": 1,
    },
    "extract": {"calls_today": 4, "daily_limit": 1000, "unlimited": False},
    "has_webhook_secret": True,
}


def test_credit_pool_and_price_list_parse() -> None:
    u = Usage.model_validate(POOL_PAYLOAD)
    assert u.plan == "pro"
    assert u.plan_label == "Pro"
    assert isinstance(u.credits, UsageCredits)
    assert (u.credits.total, u.credits.used, u.credits.remaining, u.credits.extra) == (1320, 140, 1300, 120)
    assert u.credits.resets_at == "2027-03-01T00:00:00+00:00"
    assert u.costs["fact"] == 1
    assert isinstance(u.extract, UsageExtract)
    assert u.extract.calls_today == 4
    assert u.has_webhook_secret is True


def test_deprecated_usage_fields_absent() -> None:
    for removed in ("verify", "ask", "assess", "quota_resets_at", "cost_options"):
        assert removed not in Usage.model_fields
    assert "bonus" not in UsageCredits.model_fields


def test_minimal_usage_payload_uses_clean_defaults() -> None:
    u = Usage.model_validate({"plan": "free"})
    assert u.credits.total == 0
    assert u.credits.remaining == 0
    assert u.costs == {}
    assert u.extract.calls_today == 0
    assert u.has_webhook_secret is False


def test_coverage_reason_values() -> None:
    assert get_args(CoverageReason) == ("plan", "account", "verdict", "quality", "withdrawn", "issue_failed")
