"""Verify the clean canonical v5/2027-02-01 public export surface."""

from __future__ import annotations

import time

import lenz_io
import lenz_io.client


def test_canonical_exports_resolve() -> None:
    for name in lenz_io.__all__:
        assert hasattr(lenz_io, name), f"lenz_io missing {name}"
    for name in lenz_io.client.__all__:
        assert hasattr(lenz_io.client, name), f"lenz_io.client missing {name}"
    assert lenz_io.API_VERSION == "2027-02-01"
    assert lenz_io.client.API_VERSION == "2027-02-01"


def test_deprecated_symbols_removed() -> None:
    removed = (
        "AssessClaim",
        "AssessResponse",
        "AssessStatus",
        "AccuracyVerdict",
        "BatchAccepted",
        "BatchClaimInput",
        "BatchItemResult",
        "CancelResult",
        "CandidateClaim",
        "CitationPair",
        "CitationPairInput",
        "CitationVerdict",
        "Citecheck",
        "CitecheckEvent",
        "CitecheckFailed",
        "CitecheckFailedError",
        "CitecheckStarted",
        "CitecheckTimeout",
        "CitecheckTimeoutError",
        "ClaimLocation",
        "DebateSide",
        "Depth",
        "Escalation",
        "EscalationPolicy",
        "ExtractedClaim",
        "LenzNeedsInputError",
        "LenzVerificationNotReadyError",
        "MoreClaimLocation",
        "Progress",
        "ReviewCitation",
        "ReviewCitationFailure",
        "ReviewCitationIssue",
        "ReviewClaim",
        "ReviewEscalateInput",
        "ReviewFailure",
        "ReviewIssue",
        "ReviewIssues",
        "SearchedPage",
        "SuggestedEdit",
        "SuggestedEdits",
        "TaskAccepted",
        "TaskAcceptedResult",
        "TaskStatus",
        "UsageCapacity",
        "VerdictLabel",
        "Verification",
        "VerificationCancelled",
        "VerificationCompleted",
        "VerificationFailed",
        "VerificationList",
        "VerificationListItem",
        "VerificationNeedsInput",
        "VerificationResult",
        "VerificationTrace",
        "VerificationVerdict",
        "VerifyBatchItem",
    )
    for name in removed:
        assert not hasattr(lenz_io, name), f"removed symbol still exposed: {name}"
        assert name not in lenz_io.__all__


def test_patched_modules_present() -> None:
    assert lenz_io.client.time is time
