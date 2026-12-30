"""Official Python SDK for the Lenz Accuracy Verification API (protocol ``2027-02-01``).

    pip install lenz-io

Three canonical operations check the statements, figures, logic, visuals, and
citations in your work — ``review`` (a whole document), ``extract`` (pull
verifiable factual statements out of text or a file), and ``check`` (run ``fact``
or ``citation`` on 1-20 items). ``continue_review`` checks what a finished review
left open:

    from lenz_io import Lenz
    client = Lenz()  # reads LENZ_API_KEY

    # 1. /review — whole document across fact, citation, math, visual, logic, and reference verifiers
    review = client.review_and_wait(text=draft, max_checks=25)
    for finding in review.findings:
        if finding.flagged:
            print(finding.verifier, finding.verdict, finding.statement)

    # Check what the review left open, without resubmitting the document
    if review.unchecked or review.pending_verifiers:
        review = client.continue_review_and_wait(review.review_id)

    # 2. /extract — pull verifiable factual statements out of text
    out = client.extract(text=llm_output)
    statements = [s.statement for s in out.statements]

    # 3. /check — run one verifier ('fact' | 'citation') on up to 20 items
    checked = client.check_and_wait(verifier="fact", items=statements[:20])
    for finding in checked.findings:
        print(finding.verdict, finding.statement)

The same calls from asyncio, as coroutines:

    from lenz_io import AsyncLenz

    async with AsyncLenz() as client:
        checked = await client.check_and_wait(verifier="fact", statement="...")
        print(checked.findings[0].verdict)

See https://lenz.io/developers for the developer documentation and API reference.
"""

from typing import TYPE_CHECKING, Any

try:
    from ._version import __version__
except ImportError:
    __version__ = "0.0.0+local"

if TYPE_CHECKING:
    from .async_client import AsyncLenz

from .client import API_VERSION, DEFAULT_BASE_URL, NOT_GIVEN, Lenz, NotGiven
from .errors import (
    MAX_RETRY_AFTER_SLEEP,
    USAGE_ERROR_CODES,
    CheckFailed,
    CheckFailedError,
    CheckTimeout,
    CheckTimeoutError,
    LenzAPIError,
    LenzApiVersionError,
    LenzAuthError,
    LenzConnectionError,
    LenzError,
    LenzGoneError,
    LenzInvalidKeyError,
    LenzInvalidResponseError,
    LenzMissingKeyError,
    LenzNotFoundError,
    LenzPipelineError,
    LenzQuotaExceededError,
    LenzRateLimitError,
    LenzRequestTimeoutError,
    LenzTimeoutError,
    LenzUpstreamUnavailableError,
    LenzUsageError,
    LenzValidationError,
    LenzWebhookSignatureError,
    ReviewFailed,
    ReviewFailedError,
    ReviewTimeout,
    ReviewTimeoutError,
    UsageErrorCode,
)
from .models import (
    VERDICT_TO_TRIAGE,
    Certificate,
    CertificateListPage,
    CertificateStatus,
    CertificateSummary,
    Check,
    CheckItemInput,
    CheckListPage,
    CheckResult,
    CheckSummary,
    CheckVerifierKind,
    CitationCited,
    CitationFindingDetail,
    CitationRegistry,
    CitationSourcePage,
    Confidence,
    Coverage,
    CoverageReason,
    CoverageStatus,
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
    Position,
    Result,
    Review,
    ReviewContinuation,
    ReviewContinuationProgress,
    ReviewContinueAccepted,
    ReviewCredits,
    ReviewExport,
    ReviewExportFormat,
    ReviewFinding,
    ReviewFull,
    ReviewList,
    ReviewListItem,
    ReviewMetadataDifference,
    ReviewPolicy,
    ReviewRegistered,
    ReviewStarted,
    RunProgress,
    RunResult,
    RunStatus,
    RunWarning,
    Stats,
    SuggestedEditItem,
    Suggestion,
    SuppliedSource,
    TraceSource,
    TriageCounts,
    UncheckedItem,
    Usage,
    UsageCredits,
    UsageExtract,
    Verdict,
    VerifierKind,
    VisualFindingDetail,
)
from .webhooks import (
    REVIEW_CONTINUATION_EVENTS,
    CertificateTimestamped,
    CertificateWithdrawn,
    CheckEvent,
    CheckWebhookPayload,
    LenzWebhooks,
    ReviewContinuationEvent,
    ReviewContinuationWebhookPayload,
    ReviewEvent,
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
    "VERDICT_TO_TRIAGE",
    "AsyncLenz",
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
    "CheckVerifierKind",
    "CheckWebhookPayload",
    "CitationCited",
    "CitationFindingDetail",
    "CitationRegistry",
    "CitationSourcePage",
    "Confidence",
    "Coverage",
    "CoverageReason",
    "CoverageStatus",
    "ExtractOut",
    "ExtractResult",
    "ExtractStatus",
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
    "LenzNotFoundError",
    "LenzPipelineError",
    "LenzQuotaExceededError",
    "LenzRateLimitError",
    "LenzRequestTimeoutError",
    "LenzTimeoutError",
    "LenzUpstreamUnavailableError",
    "LenzUsageError",
    "LenzValidationError",
    "LenzWebhookSignatureError",
    "LenzWebhooks",
    "MathFindingDetail",
    "NotGiven",
    "Position",
    "Result",
    "Review",
    "ReviewContinuation",
    "ReviewContinuationEvent",
    "ReviewContinuationProgress",
    "ReviewContinuationWebhookPayload",
    "ReviewContinueAccepted",
    "ReviewCredits",
    "ReviewEvent",
    "ReviewExport",
    "ReviewExportFormat",
    "ReviewFailed",
    "ReviewFailedError",
    "ReviewFinding",
    "ReviewFull",
    "ReviewList",
    "ReviewListItem",
    "ReviewMetadataDifference",
    "ReviewPolicy",
    "ReviewRegistered",
    "ReviewStarted",
    "ReviewTimeout",
    "ReviewTimeoutError",
    "RunProgress",
    "RunResult",
    "RunStatus",
    "RunWarning",
    "Stats",
    "SuggestedEditItem",
    "Suggestion",
    "SuppliedSource",
    "TraceSource",
    "TriageCounts",
    "UncheckedItem",
    "Usage",
    "UsageCredits",
    "UsageErrorCode",
    "UsageExtract",
    "Verdict",
    "VerifierKind",
    "VisualFindingDetail",
    "WebhookEvent",
    "__version__",
    "parse_webhook",
    "verify_signature",
]


def __dir__() -> list[str]:
    return sorted({*globals(), "AsyncLenz"})


def __getattr__(name: str) -> Any:
    if name == "AsyncLenz":
        from .async_client import AsyncLenz

        return AsyncLenz
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
