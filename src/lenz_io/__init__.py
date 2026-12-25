"""Official Python SDK for the Lenz Accuracy Verification API.

    pip install lenz-io

Three canonical calls check the statements, figures, logic, visuals, and
citations in your work — ``review`` (a whole document), ``extract`` (pull
verifiable factual statements out of text or a file), and ``check`` (run one
verifier on 1-20 items). ``continue_review`` checks what a finished review left
open:

    from lenz_io import Lenz
    client = Lenz()  # reads LENZ_API_KEY

    # 1. /review — whole document across fact, citation, math, visual, logic, and reference verifiers
    review = client.review_and_wait(text=draft, max_checks=25)
    for finding in review.findings:
        if finding.is_issue:
            print(finding.verifier, finding.verdict, finding.statement)

    # Check what the review left open, without resubmitting the document
    if review.unchecked or review.pending_verifiers:
        review = client.continue_review_and_wait(review.review_id)

    # 2. /extract — pull verifiable factual statements out of text (1 check when ≥1 returned, 0 cached/empty)
    out = client.extract(text=llm_output)
    statements = [s.statement for s in out.statements]

    # 3. /check — run one verifier ('fact' | 'citation') on up to 20 items
    checked = client.check_and_wait(verifier="fact", items=statements[:20])
    for finding in checked.findings:
        print(finding.verdict, finding.statement)

The earlier single-purpose calls remain supported: ``assess``,
``verify`` / ``verify_and_wait``, ``verify_batch`` / ``verify_batch_and_wait``,
``verifications``, and ``citecheck`` / ``citecheck_and_wait``.

The same calls from asyncio, as coroutines:

    from lenz_io import AsyncLenz

    async with AsyncLenz() as client:
        checked = await client.check_and_wait(verifier="fact", statement="...")
        print(checked.findings[0].verdict)

See https://lenz.io/developers for the developer documentation and API reference.
"""

from typing import TYPE_CHECKING, Any

# Version is generated at build time by hatch-vcs from the git tag.
# `_version.py` is gitignored; falls back to "0.0.0+local" for editable
# dev installs where the file hasn't been written yet.
try:
    from ._version import __version__
except ImportError:
    __version__ = "0.0.0+local"

if TYPE_CHECKING:
    from .async_client import AsyncLenz

# Public surface
from ._core import BatchClaimInput, CitationPairInput
from .client import API_VERSION, DEFAULT_BASE_URL, NOT_GIVEN, CitationPair, Lenz, NotGiven, VerifyBatchItem
from .errors import (
    MAX_RETRY_AFTER_SLEEP,
    USAGE_ERROR_CODES,
    CheckFailed,
    CheckFailedError,
    CheckTimeout,
    CheckTimeoutError,
    CitecheckFailed,
    CitecheckFailedError,
    CitecheckTimeout,
    CitecheckTimeoutError,
    LenzAPIError,
    LenzApiVersionError,
    LenzAuthError,
    LenzConnectionError,
    LenzError,
    LenzGoneError,
    LenzInvalidKeyError,
    LenzInvalidResponseError,
    LenzMissingKeyError,
    LenzNeedsInputError,
    LenzNotFoundError,
    LenzPipelineError,
    LenzQuotaExceededError,
    LenzRateLimitError,
    LenzRequestTimeoutError,
    LenzTimeoutError,
    LenzUpstreamUnavailableError,
    LenzUsageError,
    LenzValidationError,
    LenzVerificationNotReadyError,
    LenzWebhookSignatureError,
    ReviewFailed,
    ReviewFailedError,
    ReviewTimeout,
    ReviewTimeoutError,
    UsageErrorCode,
)
from .models import (
    AccuracyVerdict,
    AssessClaim,
    Assessment,
    AssessResponse,
    AssessStatus,
    Audit,
    BatchAccepted,
    BatchItemResult,
    CancelResult,
    CandidateClaim,
    Certificate,
    CertificateListPage,
    CertificateStatus,
    CertificateSummary,
    Check,
    CheckItemInput,
    CheckListPage,
    CheckResult,
    CheckSummary,
    CitationCited,
    CitationFindingDetail,
    CitationRegistry,
    CitationSourcePage,
    CitationVerdict,
    Citecheck,
    CitecheckStarted,
    ClaimLocation,
    Confidence,
    Coverage,
    CoverageReason,
    CoverageStatus,
    DebateSide,
    Depth,
    Escalation,
    EscalationPolicy,
    Evidence,
    ExtractedClaim,
    ExtractedClaims,
    ExtractedStatement,
    ExtractOut,
    ExtractResult,
    ExtractStatus,
    FactFindingDetail,
    Failure,
    FailureBlock,
    FailureClass,
    FileInput,
    Finding,
    FindingStatus,
    FindingTriage,
    FindingVerdict,
    MathFindingDetail,
    MoreClaimLocation,
    Position,
    Progress,
    Result,
    ReviewCitation,
    ReviewCitationFailure,
    ReviewCitationIssue,
    ReviewClaim,
    ReviewContinuation,
    ReviewContinuationProgress,
    ReviewContinueAccepted,
    ReviewEscalateInput,
    ReviewExport,
    ReviewExportFormat,
    ReviewFailure,
    ReviewFinding,
    ReviewFull,
    ReviewIssue,
    ReviewIssues,
    ReviewList,
    ReviewListItem,
    ReviewMetadataDifference,
    ReviewRegistered,
    ReviewStarted,
    RunProgress,
    RunResult,
    RunStatus,
    RunWarning,
    SearchedPage,
    Source,
    Stats,
    SuggestedEdit,
    SuggestedEditItem,
    SuggestedEdits,
    Suggestion,
    SuppliedSource,
    TaskAccepted,
    TaskAcceptedResult,
    TaskStatus,
    TraceSource,
    TriageCounts,
    UncheckedItem,
    Usage,
    UsageCapacity,
    UsageCredits,
    UsageExtract,
    Verdict,
    VerdictLabel,
    Verification,
    VerificationList,
    VerificationListItem,
    VerificationResult,
    VerificationTrace,
    VerificationVerdict,
    VerifierKind,
    VisualFindingDetail,
)
from .webhooks import (
    REVIEW_CONTINUATION_EVENTS,
    CertificateTimestamped,
    CertificateWithdrawn,
    CheckEvent,
    CheckWebhookPayload,
    CitecheckEvent,
    LenzWebhooks,
    ReviewContinuationEvent,
    ReviewContinuationWebhookPayload,
    ReviewEvent,
    VerificationCancelled,
    VerificationCompleted,
    VerificationFailed,
    VerificationNeedsInput,
    WebhookEvent,
    parse_webhook,
    verify_signature,
)

__all__ = [
    "API_VERSION",
    "DEFAULT_BASE_URL",
    "MAX_RETRY_AFTER_SLEEP",
    "NOT_GIVEN",
    "REVIEW_CONTINUATION_EVENTS",
    "USAGE_ERROR_CODES",
    "AccuracyVerdict",
    "AssessClaim",
    "AssessResponse",
    "AssessStatus",
    "Assessment",
    "AsyncLenz",
    "Audit",
    "BatchAccepted",
    "BatchClaimInput",
    "BatchItemResult",
    "CancelResult",
    "CandidateClaim",
    "Certificate",
    "CertificateListPage",
    "CertificateStatus",
    "CertificateSummary",
    "CertificateTimestamped",
    "CertificateWithdrawn",
    "Check",
    "CheckEvent",
    "CheckFailed",
    "CheckFailedError",
    "CheckItemInput",
    "CheckListPage",
    "CheckResult",
    "CheckSummary",
    "CheckTimeout",
    "CheckTimeoutError",
    "CheckWebhookPayload",
    "CitationCited",
    "CitationFindingDetail",
    "CitationPair",
    "CitationPairInput",
    "CitationRegistry",
    "CitationSourcePage",
    "CitationVerdict",
    "Citecheck",
    "CitecheckEvent",
    "CitecheckFailed",
    "CitecheckFailedError",
    "CitecheckStarted",
    "CitecheckTimeout",
    "CitecheckTimeoutError",
    "ClaimLocation",
    "Confidence",
    "Coverage",
    "CoverageReason",
    "CoverageStatus",
    "DebateSide",
    "Depth",
    "Escalation",
    "EscalationPolicy",
    "Evidence",
    "ExtractOut",
    "ExtractResult",
    "ExtractStatus",
    "ExtractedClaim",
    "ExtractedClaims",
    "ExtractedStatement",
    "FactFindingDetail",
    "Failure",
    "FailureBlock",
    "FailureClass",
    "FileInput",
    "Finding",
    "FindingStatus",
    "FindingTriage",
    "FindingVerdict",
    "Lenz",
    "LenzAPIError",
    "LenzApiVersionError",
    "LenzAuthError",
    "LenzConnectionError",
    "LenzError",
    "LenzGoneError",
    "LenzInvalidKeyError",
    "LenzInvalidResponseError",
    "LenzMissingKeyError",
    "LenzNeedsInputError",
    "LenzNotFoundError",
    "LenzPipelineError",
    "LenzQuotaExceededError",
    "LenzRateLimitError",
    "LenzRequestTimeoutError",
    "LenzTimeoutError",
    "LenzUpstreamUnavailableError",
    "LenzUsageError",
    "LenzValidationError",
    "LenzVerificationNotReadyError",
    "LenzWebhookSignatureError",
    "LenzWebhooks",
    "MathFindingDetail",
    "MoreClaimLocation",
    "NotGiven",
    "Position",
    "Progress",
    "Result",
    "ReviewCitation",
    "ReviewCitationFailure",
    "ReviewCitationIssue",
    "ReviewClaim",
    "ReviewContinuation",
    "ReviewContinuationEvent",
    "ReviewContinuationProgress",
    "ReviewContinuationWebhookPayload",
    "ReviewContinueAccepted",
    "ReviewEscalateInput",
    "ReviewEvent",
    "ReviewExport",
    "ReviewExportFormat",
    "ReviewFailed",
    "ReviewFailedError",
    "ReviewFailure",
    "ReviewFinding",
    "ReviewFull",
    "ReviewIssue",
    "ReviewIssues",
    "ReviewList",
    "ReviewListItem",
    "ReviewMetadataDifference",
    "ReviewRegistered",
    "ReviewStarted",
    "ReviewTimeout",
    "ReviewTimeoutError",
    "RunProgress",
    "RunResult",
    "RunStatus",
    "RunWarning",
    "SearchedPage",
    "Source",
    "Stats",
    "SuggestedEdit",
    "SuggestedEditItem",
    "SuggestedEdits",
    "Suggestion",
    "SuppliedSource",
    "TaskAccepted",
    "TaskAcceptedResult",
    "TaskStatus",
    "TraceSource",
    "TriageCounts",
    "UncheckedItem",
    "Usage",
    "UsageCapacity",
    "UsageCredits",
    "UsageErrorCode",
    "UsageExtract",
    "Verdict",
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
    "VerifierKind",
    "VerifyBatchItem",
    "VisualFindingDetail",
    "WebhookEvent",
    "__version__",
    "parse_webhook",
    "verify_signature",
]


def __dir__() -> list[str]:
    return sorted({*globals(), "AsyncLenz"})


def __getattr__(name: str) -> Any:
    # ``AsyncLenz`` is imported on first use, so ``import lenz_io`` (and the
    # ``lenz`` CLI) does not load asyncio and the async client for sync users.
    if name == "AsyncLenz":
        from .async_client import AsyncLenz

        return AsyncLenz
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
