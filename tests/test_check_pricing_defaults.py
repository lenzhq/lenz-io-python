"""Fallback check pricing for deprecated Usage capability blocks."""

from __future__ import annotations

import warnings

from lenz_io.models import _BLOCK_COSTS, Usage


def test_block_costs_fallback_table_is_one_check_without_retired_ask() -> None:
    assert _BLOCK_COSTS == (("verify", 1), ("assess", 1))


def test_usage_fallback_projects_verify_and_assess_at_one_check_each() -> None:
    usage = Usage.model_validate(
        {
            "plan": "pro",
            "credits": {"total": 250, "used": 40, "remaining": 210, "extra": 15},
        }
    )
    assert usage.verify.quota_total == 250
    assert usage.verify.remaining == 210
    assert usage.verify.bonus == 15
    assert usage.assess.quota_total == 250
    assert usage.assess.remaining == 210
    assert usage.assess.bonus == 15
    # Retired ``ask`` is no longer synthesized when the server omits it.
    assert usage.ask.quota_total == 0
    assert usage.ask.remaining == 0
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        assert usage.verify.credits == 15
        assert usage.assess.credits == 15
