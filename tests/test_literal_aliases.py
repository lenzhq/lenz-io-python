"""Canonical ``2027-02-01`` Literal aliases and 1-to-1 verdict -> triage mapping."""

from __future__ import annotations

from typing import get_args

import lenz_io
from lenz_io import (
    VERDICT_TO_TRIAGE,
    CheckVerifierKind,
    Confidence,
    ExtractStatus,
    FailureClass,
    Finding,
    FindingStatus,
    FindingTriage,
    FindingVerdict,
    RunResult,
    RunStatus,
    Verdict,
    VerifierKind,
)


def test_the_values() -> None:
    assert get_args(Verdict) == (
        "Supported",
        "Partly supported",
        "Partly contradicted",
        "Contradicted",
        "Insufficient evidence",
    )
    assert get_args(FindingVerdict) == (*get_args(Verdict), "Not checked")
    assert get_args(FindingTriage) == ("fix", "review", "ok", "not_checked")
    assert get_args(VerifierKind) == ("fact", "citation", "math", "visual", "logic", "reference")
    assert get_args(CheckVerifierKind) == ("fact", "citation")
    assert get_args(FindingStatus) == ("completed", "failed")
    assert get_args(FailureClass) == ("upstream_unavailable", "invalid_input", "cancelled", "internal")
    assert get_args(Confidence) == ("low", "medium", "high")
    assert get_args(ExtractStatus) == ("ready", "no_checkable_claim", "no_match")
    assert get_args(RunStatus) == ("queued", "running", "completed", "failed", "cancelled")
    assert get_args(RunResult) == ("clean", "needs_review", "issues_found", "incomplete", "unchecked")


def test_verdict_to_triage_is_one_to_one() -> None:
    assert VERDICT_TO_TRIAGE == {
        "Supported": "ok",
        "Partly supported": "review",
        "Insufficient evidence": "review",
        "Partly contradicted": "fix",
        "Contradicted": "fix",
        "Not checked": "not_checked",
    }
    for verdict, triage in VERDICT_TO_TRIAGE.items():
        f = Finding.model_validate({"index": 0, "verifier": "fact", "status": "completed", "verdict": verdict})
        assert f.effective_triage == triage
        assert f.flagged is (triage in ("fix", "review"))


def test_exported() -> None:
    for name in (
        "VERDICT_TO_TRIAGE",
        "Verdict",
        "FindingVerdict",
        "FindingTriage",
        "VerifierKind",
        "CheckVerifierKind",
        "FailureClass",
        "Confidence",
        "ExtractStatus",
    ):
        assert name in lenz_io.__all__


def test_fields_stay_open_strings() -> None:
    f = Finding.model_validate({"verdict": "FutureLabel", "confidence": "unknown"})
    assert f.verdict == "FutureLabel"
    assert f.confidence == "unknown"
    assert f.effective_triage is None
    assert f.flagged is False
