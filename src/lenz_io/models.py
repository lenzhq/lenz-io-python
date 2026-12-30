"""Pydantic models mirroring the canonical ``2027-02-01`` Lenz Public API surface.

Unified 5-verdict scale across all six verifiers (``fact``, ``citation``, ``math``,
``visual``, ``logic``, ``reference``), with 1-to-1 triage mapping:

- ``Supported``           -> ``ok``
- ``Partly supported``    -> ``review``
- ``Insufficient evidence`` -> ``review``
- ``Partly contradicted`` -> ``fix``
- ``Contradicted``        -> ``fix``
- ``Not checked``         -> ``not_checked``
"""

from __future__ import annotations

import copy
import os
import typing
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, BinaryIO, ClassVar, Literal, TypeAlias, TypedDict

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)
from typing_extensions import Required, Self

from .errors import ResponseHeaders


def _json_copy(value: Any) -> Any:
    """Fast deep copy of parsed JSON (dicts, lists, scalars)."""
    if isinstance(value, dict):
        return {k: _json_copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_copy(v) for v in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return copy.deepcopy(value)


class _Body(dict[str, Any]):
    """A parsed JSON response object carrying its HTTP status, headers, and
    validation-error mapper."""

    __slots__ = ("headers", "http_status", "unreadable")

    def __init__(
        self,
        parsed: dict[str, Any],
        *,
        http_status: int,
        headers: ResponseHeaders,
        unreadable: Callable[[ValidationError], Exception] | None = None,
    ) -> None:
        super().__init__(parsed)
        self.http_status = http_status
        self.headers = headers
        self.unreadable = unreadable

    def __reduce__(self) -> tuple[Any, ...]:
        return (dict, (dict(self),))


def _is_idempotent_replayed(headers: ResponseHeaders) -> bool:
    value = headers.get("Idempotent-Replayed")
    return isinstance(value, str) and value.strip().lower() == "true"


class _Meta:
    """Response metadata (HTTP status, headers, idempotent replay flag)."""

    __slots__ = ("_nested", "headers", "http_status", "replayed", "top")

    def __init__(
        self,
        http_status: int,
        headers: ResponseHeaders,
        top: bool = True,
        replayed: bool | None = None,
    ) -> None:
        self.http_status = http_status
        self.headers = headers
        self.top = top
        self.replayed = _is_idempotent_replayed(headers) if (replayed is None and top) else bool(replayed)
        self._nested: _Meta | None = None

    def nested(self) -> _Meta:
        if not self.top:
            return self
        if self._nested is None:
            self._nested = _Meta(self.http_status, self.headers, top=False, replayed=False)
        return self._nested

    def __reduce__(self) -> tuple[Any, ...]:
        default = _is_idempotent_replayed(self.headers) if self.top else False
        if self.replayed == default:
            return (_Meta, (self.http_status, self.headers, self.top))
        return (_Meta, (self.http_status, self.headers, self.top, self.replayed))


class _Received:
    """Holds a model's raw JSON dict alongside its :class:`_Meta`."""

    __slots__ = ("body", "meta")

    def __init__(self, body: dict[str, Any] | None, meta: _Meta) -> None:
        self.body = body
        self.meta = meta

    def __reduce__(self) -> tuple[Any, ...]:
        return (_Received, (self.body, self.meta))

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _Received):
            return self.body == other.body
        return self.body == other

    __hash__ = None  # type: ignore[assignment]


def _set_raw(model: Any, body: dict[str, Any] | None, meta: _Meta | None) -> None:
    value = body if meta is None else _Received(body, meta)
    private = getattr(model, "__pydantic_private__", None)
    if isinstance(private, dict):
        private["_raw"] = value
    else:
        model._raw = value


def _body_of(model: Any) -> Any:
    stored = getattr(model, "_raw", None)
    return stored.body if isinstance(stored, _Received) else stored


def _meta_of(model: Any) -> _Meta | None:
    stored = getattr(model, "_raw", None)
    return stored.meta if isinstance(stored, _Received) else None


def _mark_replayed(model: Any) -> None:
    """Mark ``model`` as originating from an idempotent replay."""
    if not isinstance(model, _Lax):
        return
    meta = _meta_of(model)
    if meta is not None:
        new_meta = _Meta(meta.http_status, meta.headers, top=meta.top, replayed=True)
    else:
        new_meta = _Meta(0, ResponseHeaders(), top=False, replayed=True)
    _set_raw(model, _body_of(model), new_meta)


_NESTED_FIELDS: dict[type, tuple[tuple[str, str], ...]] = {}


def _holds_a_model(annotation: Any) -> bool:
    if typing.get_origin(annotation) is None and isinstance(annotation, type):
        return issubclass(annotation, BaseModel)
    return any(_holds_a_model(arg) for arg in typing.get_args(annotation))


def _nested_fields(cls: type) -> tuple[tuple[str, str], ...]:
    fields = _NESTED_FIELDS.get(cls)
    if fields is None:
        fields = tuple(
            (name, field.alias or name)
            for name, field in cls.model_fields.items()  # type: ignore[attr-defined]
            if _holds_a_model(field.annotation)
        )
        _NESTED_FIELDS[cls] = fields
    return fields


def _hand_out_raw(model: Any, original: Any, meta: _Meta | None = None) -> None:
    if not isinstance(original, dict):
        _set_raw(model, None, meta)
        return
    _set_raw(model, dict(original) if isinstance(original, _Body) else original, meta)
    values = model.__dict__
    inner = meta.nested() if meta is not None else None
    for name, key in _nested_fields(type(model)):
        value = values.get(name)
        part = original.get(key)
        if isinstance(value, _Lax):
            _hand_out_one(value, part, inner)
        elif isinstance(value, list):
            parts = part if isinstance(part, list) else ()
            for index, item in enumerate(value):
                if isinstance(item, _Lax):
                    _hand_out_one(item, parts[index] if index < len(parts) else None, inner)


def _hand_out_one(value: _Lax, part: Any, meta: _Meta | None) -> None:
    if isinstance(part, _Lax):
        return
    _hand_out_raw(value, part, meta)


def _none_to_str(value: Any) -> Any:
    return "" if value is None else value


def _none_to_int(value: Any) -> Any:
    return 0 if value is None else value


def _none_to_list(value: Any) -> Any:
    return [] if value is None else value


def _none_to_bool(value: Any) -> Any:
    return False if value is None else value


class _Lax(BaseModel):
    """Base model that tolerates extra fields for forward compatibility while
    dropping known retired legacy fields from ``model_dump()`` (keeping them in
    ``.raw`` intact)."""

    model_config = ConfigDict(extra="allow")

    _retired_extra_keys: ClassVar[frozenset[str]] = frozenset()
    _raw: Any = PrivateAttr(default=None)

    @model_validator(mode="after")
    def _strip_retired_extras(self) -> Self:
        if self._retired_extra_keys and self.__pydantic_extra__:
            for key in self._retired_extra_keys:
                self.__pydantic_extra__.pop(key, None)
        return self

    @classmethod
    def model_validate(cls, obj: Any, **kwargs: Any) -> Self:
        try:
            model = super().model_validate(obj, **kwargs)
        except ValidationError as exc:
            if isinstance(obj, _Body) and obj.unreadable is not None:
                raise obj.unreadable(exc) from exc
            raise
        if isinstance(obj, dict) and isinstance(model, _Lax):
            _hand_out_raw(model, obj, _Meta(obj.http_status, obj.headers) if isinstance(obj, _Body) else None)
        return model

    @property
    def http_status(self) -> int | None:
        meta = _meta_of(self)
        return meta.http_status if meta is not None and meta.top else None

    @property
    def headers(self) -> ResponseHeaders | None:
        meta = _meta_of(self)
        return meta.headers if meta is not None and meta.top else None

    @property
    def idempotent_replayed(self) -> bool:
        """True when the originating POST carried ``Idempotent-Replayed: true``."""
        meta = _meta_of(self)
        return meta.replayed if meta is not None else False

    @property
    def raw(self) -> dict[str, Any] | None:
        """Deep copy of the raw JSON object this model was validated from, or ``None``."""
        body = _body_of(self)
        return _json_copy(body) if isinstance(body, dict) else None


class Result(_Lax):
    """Base class for every top-level result returned by a client call."""

    @property
    def http_status(self) -> int:
        meta = _meta_of(self)
        return meta.http_status if meta is not None and meta.top else 0

    @property
    def headers(self) -> ResponseHeaders:
        meta = _meta_of(self)
        return meta.headers if meta is not None and meta.top else ResponseHeaders()


# ── Canonical vocabulary & Literal aliases ───────────────────────────────

FailureClass: TypeAlias = Literal[
    "upstream_unavailable",
    "invalid_input",
    "cancelled",
    "internal",
]

VerifierKind: TypeAlias = Literal["fact", "citation", "math", "visual", "logic", "reference"]
CheckVerifierKind: TypeAlias = Literal["fact", "citation"]
FindingStatus: TypeAlias = Literal["completed", "failed"]

#: Unified 5-verdict scale across all verifiers.
Verdict: TypeAlias = Literal[
    "Supported",
    "Partly supported",
    "Partly contradicted",
    "Contradicted",
    "Insufficient evidence",
]

#: Verdict on a ``Finding``: the 5-verdict scale plus ``"Not checked"`` when an item
#: could not be settled (e.g. an unreadable cited page).
FindingVerdict: TypeAlias = Literal[Verdict, "Not checked"]

#: Retired verdict labels from earlier API versions; rejected on ``2027-02-01`` findings.
_RETIRED_VERDICTS: frozenset[str] = frozenset(
    {
        "True",
        "Mostly True",
        "Mixed",
        "Mostly False",
        "False",
        "No Public Record",
        "Accurate",
        "Mostly accurate",
        "Mostly inaccurate",
        "Inaccurate",
        "Unsupported",
        "No evidence",
    }
)

Confidence: TypeAlias = Literal["low", "medium", "high"]
FindingTriage: TypeAlias = Literal["fix", "review", "ok", "not_checked"]
RunStatus: TypeAlias = Literal["queued", "running", "completed", "failed", "cancelled"]
RunResult: TypeAlias = Literal["clean", "needs_review", "issues_found", "incomplete", "unchecked"]
ExtractStatus: TypeAlias = Literal["ready", "no_checkable_claim", "no_match"]
CoverageStatus: TypeAlias = Literal["covered", "uncovered", "pending_timestamp"]
CoverageReason: TypeAlias = Literal[
    "plan",
    "account",
    "verdict",
    "quality",
    "withdrawn",
    "issue_failed",
]
CertificateStatus: TypeAlias = Literal["covered", "pending_timestamp", "withdrawn"]
ReviewExportFormat: TypeAlias = Literal["docx", "pdf"]
FileInput: TypeAlias = str | os.PathLike[str] | bytes | BinaryIO

#: Canonical 1-to-1 verdict -> triage mapping on API version ``2027-02-01``.
VERDICT_TO_TRIAGE: dict[str, FindingTriage] = {
    "Supported": "ok",
    "Partly supported": "review",
    "Insufficient evidence": "review",
    "Partly contradicted": "fix",
    "Contradicted": "fix",
    "Not checked": "not_checked",
}


# ── Input TypedDicts ─────────────────────────────────────────────────────


class CheckItemInput(TypedDict, total=False):
    """One statement item for ``check()`` / ``check_and_wait()``."""

    statement: str
    positions: list[dict[str, Any]]
    context: str
    url: str
    doi: str
    cite: str
    quotes: list[str]
    cited_title: str
    cited_authors: list[str]
    cited_year: str
    cited_journal: str
    source_text: str
    published_date: str


class SuppliedSource(TypedDict, total=False):
    """A caller-supplied reference document for ``review``, ``review_file``, or ``check``."""

    text: Required[str]
    url: str
    doi: str
    cite: str
    title: str
    published_date: str


# ── Shared & account models ──────────────────────────────────────────────


class TraceSource(_Lax):
    """A source cited in a fact finding (live web or caller-supplied)."""

    title: str = ""
    url: str = ""
    source_name: str = ""
    origin: str = "web"

    @field_validator("origin", mode="before")
    @classmethod
    def _coerce_origin(cls, value: Any) -> Any:
        if value is None or value == "":
            return "web"
        return value


class Coverage(_Lax):
    """Warranty state for your account on a completed fact finding."""

    status: str = "uncovered"
    reasons: list[str] = Field(default_factory=list)
    certificate_id: str | None = None
    certificate_url: str | None = None
    as_of: str | None = None
    currency: str = ""
    cap: int = 0
    aggregate: int = 0
    terms_version: str = ""


class Certificate(Result):
    """Signed Covered Verification warranty certificate (``GET /certificates/{id}``)."""

    document_version: int = 0
    certificate_id: str = ""
    record_version: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    leaf: str = ""
    signature: str | None = None
    key_id: str | None = None
    anchors: dict[str, Any] = Field(default_factory=dict)
    withdrawn_at: str | None = None
    keys_url: str = ""
    verifier_url: str = ""


class CertificateSummary(_Lax):
    """Summary of one Covered Verification warranty certificate from ``GET /certificates``."""

    _null_str = field_validator(
        "certificate_id",
        "certificate_url",
        "status",
        "statement",
        "verdict",
        "as_of",
        "issued_at",
        "currency",
        "terms_version",
        mode="before",
    )(_none_to_str)
    _null_int = field_validator("cap", "aggregate", mode="before")(_none_to_int)

    certificate_id: str = ""
    certificate_url: str = ""
    status: str = ""
    statement: str = ""
    verdict: str = ""
    as_of: str = ""
    issued_at: str = ""
    timestamped_at: str | None = None
    withdrawn_at: str | None = None
    review_id: str | None = None
    check_id: str | None = None
    currency: str = ""
    cap: int = 0
    aggregate: int = 0
    terms_version: str = ""


class CertificateListPage(Result):
    """One page of warranty certificates from ``GET /certificates``."""

    items: list[CertificateSummary] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 20


class Position(_Lax):
    """One character-offset span in the submitted text (Unicode code points, end exclusive)."""

    start: int | None = None
    end: int | None = None
    text: str | None = None


class ExtractedStatement(_Lax):
    """One checkable statement returned by ``POST /extract`` or ``POST /extract/file``."""

    statement: str = ""
    positions: list[Position] | None = None


class ExtractedClaims(Result):
    """Output of ``POST /extract`` and ``POST /extract/file``."""

    _retired_extra_keys: ClassVar[frozenset[str]] = frozenset(
        {"claims", "claim", "identified_claims", "candidate_claims", "locations"}
    )

    status: str = ""
    statements: list[ExtractedStatement] = Field(default_factory=list)
    language: str | None = None


ExtractResult = ExtractedClaims
ExtractOut = ExtractedClaims


class UsageCredits(_Lax):
    """The account's unified check balance (wire key ``credits``)."""

    _retired_extra_keys: ClassVar[frozenset[str]] = frozenset({"bonus"})

    total: int = 0
    used: int = 0
    remaining: int = 0
    extra: int = 0
    resets_at: str | None = None


class UsageExtract(_Lax):
    """Daily ``/extract`` call counter."""

    calls_today: int = 0
    daily_limit: int = 0
    unlimited: bool = False


class Usage(Result):
    """Returned by ``GET /me/usage`` — account plan, check balance, costs, and extract quota."""

    _retired_extra_keys: ClassVar[frozenset[str]] = frozenset(
        {"verify", "ask", "assess", "quota_resets_at", "cost_options"}
    )

    plan: str = ""
    plan_label: str = ""
    credits: UsageCredits = Field(default_factory=UsageCredits)
    costs: dict[str, int] = Field(default_factory=dict)
    extract: UsageExtract = Field(default_factory=UsageExtract)
    has_webhook_secret: bool = False


class FailureBlock(_Lax):
    """Structured failure details on a failed review, continuation, check, or finding."""

    _retired_extra_keys: ClassVar[frozenset[str]] = frozenset({"failure_reason"})

    code: str | None = None
    detail: str | None = None
    failure_class: str | None = ""
    retryable: bool | None = None
    hint: str | None = None
    docs_url: str | None = ""


Failure = FailureBlock


# ── Unified findings, /check, and /review ────────────────────────────────


class ReviewStarted(Result):
    """Returned by ``POST /review`` and ``POST /review/file`` (HTTP 202)."""

    review_id: str = ""
    status: str = "queued"
    kept: bool | None = None

    _settled_by_conflict: bool = PrivateAttr(default=False)

    @property
    def settled_by_conflict(self) -> bool:
        """True when settled by a 409 ``idempotency_conflict`` naming the review."""
        return self._settled_by_conflict


@dataclass(slots=True)
class ReviewExport:
    """Binary document exported from a completed review (``GET /reviews/{id}/export``)."""

    data: bytes = field(repr=False)
    filename: str
    content_type: str
    format: str
    source: str | None = None
    http_status: int = 200


class ReviewPolicy(_Lax):
    """Resolved run configuration echoed on reviews."""

    max_checks: int | None = None
    verifiers: list[str] = Field(default_factory=list)
    suggest_edits: bool = False


class ReviewCredits(_Lax):
    """Checks billed for a review, continuation, or check (wire key ``credits``)."""

    charged: int = 0


class ReviewRegistered(_Lax):
    """Bibliographic registry record of a cited work."""

    title: str | None = None
    authors: list[str] = Field(default_factory=list)
    year: int | None = None
    journal: str | None = None


class ReviewMetadataDifference(_Lax):
    """One field mismatch between the draft reference and the registry record."""

    field: str = ""
    cited: str | None = None
    registered: str | None = None


class UncheckedItem(_Lax):
    """An unchecked overflow item from ``review.unchecked``."""

    item_id: str | None = None
    verifier: str = "fact"
    statement: str = ""
    citation: str | None = None
    positions: list[Position] = Field(default_factory=list)


class SuggestedEditItem(_Lax):
    """One character-offset replacement inside ``finding.suggestion.edits``."""

    start: int = 0
    end: int = 0
    text: str = ""
    replacement: str = ""


class Suggestion(_Lax):
    """Unified rewrite and character-level edits for a finding."""

    rewrite: str | None = None
    edits: list[SuggestedEditItem] = Field(default_factory=list)


class FactFindingDetail(_Lax):
    """Fact-verifier detail block on a ``Finding``."""

    sources: list[TraceSource] = Field(default_factory=list)
    sources_researched: int | None = None
    url: str | None = None
    coverage: Coverage | None = None


class CitationCited(_Lax):
    """What the draft cited on a citation finding."""

    reference: str | None = None
    url: str | None = None
    doi: str | None = None
    quotes: list[str] = Field(default_factory=list)


class CitationSourcePage(_Lax):
    """The source page or record read for a citation finding."""

    url: str | None = None
    title: str | None = None
    published_date: str | None = None
    language: str | None = None
    version: str | None = None
    read: str | None = None


class CitationRegistry(_Lax):
    """Bibliographic registry record and differences for a citation finding."""

    registered: ReviewRegistered | None = None
    differences: list[ReviewMetadataDifference] = Field(default_factory=list)


class CitationFindingDetail(_Lax):
    """Citation-verifier detail block on a ``Finding``."""

    cited: CitationCited = Field(default_factory=CitationCited)
    source: CitationSourcePage = Field(default_factory=CitationSourcePage)
    reason: str | None = None
    snippet: str | None = None
    missing_quote: str | None = None
    registry: CitationRegistry = Field(default_factory=CitationRegistry)
    hint: str | None = None


class MathFindingDetail(_Lax):
    """Math-verifier (``verifier == "math"``) reported vs. computed values."""

    reported: str | None = None
    computed: str | None = None
    difference: str | None = None
    kind: str | None = None


class VisualFindingDetail(_Lax):
    """Visual-verifier (``verifier == "visual"``) exhibit vs. prose details."""

    figure_label: str | None = None
    figure_value: str | None = None
    prose_claim: str | None = None


class Finding(_Lax):
    """Unified finding returned in ``review.findings`` and ``check.findings``."""

    _retired_extra_keys: ClassVar[frozenset[str]] = frozenset({"is_issue", "review_index"})

    index: int = 0
    item_id: str | None = None
    verifier: str = "fact"
    status: str = "completed"
    triage: str | None = None
    statement: str | None = None
    positions: list[Position] | None = None
    verdict: str | None = None
    confidence: str | None = None
    rationale: str | None = None
    suggestion: Suggestion | None = None
    fact: FactFindingDetail | None = None
    citation: CitationFindingDetail | None = None
    math: MathFindingDetail | None = None
    visual: VisualFindingDetail | None = None
    failure: Failure | None = None

    @field_validator("verdict")
    @classmethod
    def _reject_retired_verdict(cls, value: str | None) -> str | None:
        if value is not None and value in _RETIRED_VERDICTS:
            raise ValueError(
                f"Retired verdict {value!r} is not valid on API version 2027-02-01; "
                f"expected one of {sorted(VERDICT_TO_TRIAGE)}."
            )
        return value

    @model_validator(mode="after")
    def _check_verdict_triage_consistency(self) -> Self:
        if self.verdict is not None and self.verdict in VERDICT_TO_TRIAGE and self.triage is not None:
            expected = VERDICT_TO_TRIAGE[self.verdict]
            if self.triage != expected:
                raise ValueError(
                    f"Inconsistent triage {self.triage!r} for verdict {self.verdict!r} (expected {expected!r})."
                )
        return self

    @property
    def effective_triage(self) -> FindingTriage | None:
        """Server ``triage``, or the canonical 1-to-1 triage derived from ``verdict``."""
        if self.triage in ("fix", "review", "ok", "not_checked"):
            return self.triage  # type: ignore[return-value]
        return VERDICT_TO_TRIAGE.get(self.verdict or "")

    @property
    def flagged(self) -> bool:
        """True when this finding needs attention (``triage`` in ``("fix", "review")``)."""
        return self.effective_triage in ("fix", "review")


ReviewFinding = Finding


class RunProgress(_Lax):
    """Live progress snapshot on an in-flight review or check."""

    _null_str = field_validator("message", mode="before")(_none_to_str)
    _null_int = field_validator("completed", mode="before")(_none_to_int)

    message: str = ""
    completed: int = 0
    total: int | None = None


class TriageCounts(_Lax):
    """Counts of findings per server triage bucket on :class:`Stats`."""

    _null_int = field_validator("fix", "review", "ok", "not_checked", mode="before")(_none_to_int)

    fix: int = 0
    review: int = 0
    ok: int = 0
    not_checked: int = 0


class Stats(_Lax):
    """Unified run counts on reviews and checks."""

    _retired_extra_keys: ClassVar[frozenset[str]] = frozenset({"checked", "issues"})
    _null_int = field_validator("completed", "failed", "unchecked", mode="before")(_none_to_int)

    triage: TriageCounts | None = None
    completed: int = 0
    failed: int = 0
    unchecked: int = 0
    sources: int | None = None
    domains: int | None = None


class RunWarning(_Lax):
    """Non-fatal run warning on a review or check."""

    _null_str = field_validator("code", "message", mode="before")(_none_to_str)

    code: str = ""
    verifier: str | None = None
    message: str = ""


class Check(Result):
    """Unified response for ``POST /check``, ``GET /checks/{check_id}``, and
    ``POST /checks/{check_id}/cancel``."""

    _retired_extra_keys: ClassVar[frozenset[str]] = frozenset({"outcome"})
    _null_warnings = field_validator("warnings", mode="before")(_none_to_list)

    check_id: str = ""
    verifier: str = "fact"
    status: str = "queued"
    result: str | None = None
    created_at: str = ""
    completed_at: str | None = None
    language: str = "en"
    poll_after_seconds: int | None = None
    progress: RunProgress | None = None
    stats: Stats | None = None
    credits: ReviewCredits = Field(default_factory=ReviewCredits)
    findings: list[Finding] = Field(default_factory=list)
    warnings: list[RunWarning] = Field(default_factory=list)
    failure: Failure | None = None

    _settled_by_conflict: bool = PrivateAttr(default=False)

    @property
    def settled_by_conflict(self) -> bool:
        """True when settled by a 409 ``idempotency_conflict`` naming the check."""
        return self._settled_by_conflict


CheckResult = Check


class CheckSummary(_Lax):
    """Summary of one check returned by ``GET /checks``."""

    _null_str = field_validator("check_id", "verifier", "status", "created_at", "language", mode="before")(_none_to_str)
    _null_purged = field_validator("purged", mode="before")(_none_to_bool)

    @field_validator("credits", mode="before")
    @classmethod
    def _null_credits(cls, value: Any) -> Any:
        return ReviewCredits() if value is None else value

    check_id: str = ""
    verifier: str = "fact"
    status: str = ""
    result: str | None = None
    review_id: str | None = None
    created_at: str = ""
    completed_at: str | None = None
    language: str = "en"
    stats: Stats | None = None
    credits: ReviewCredits = Field(default_factory=ReviewCredits)
    failure: Failure | None = None
    purged: bool = False


class CheckListPage(Result):
    """One page of checks from ``GET /checks``."""

    items: list[CheckSummary] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 20


class ReviewContinuationProgress(_Lax):
    """Item counts for a review continuation."""

    _null_int = field_validator("total", "completed", "failed", "remaining", mode="before")(_none_to_int)

    total: int = 0
    completed: int = 0
    failed: int = 0
    remaining: int = 0


class ReviewContinuation(_Lax):
    """Status and progress of one continuation of a review."""

    _null_str = field_validator("run_id", "status", mode="before")(_none_to_str)

    @field_validator("progress", mode="before")
    @classmethod
    def _null_progress(cls, value: Any) -> Any:
        return ReviewContinuationProgress() if value is None else value

    @field_validator("credits", mode="before")
    @classmethod
    def _null_credits(cls, value: Any) -> Any:
        return ReviewCredits() if value is None else value

    run_id: str = ""
    status: str = ""
    progress: ReviewContinuationProgress = Field(default_factory=ReviewContinuationProgress)
    credits: ReviewCredits = Field(default_factory=ReviewCredits)
    failure: FailureBlock | None = None


class ReviewContinueAccepted(Result):
    """Returned by ``POST /reviews/{review_id}/continue`` (HTTP 202) when queued."""

    _null_str = field_validator("review_id", mode="before")(_none_to_str)

    @field_validator("continuation", mode="before")
    @classmethod
    def _null_continuation(cls, value: Any) -> Any:
        return ReviewContinuation() if value is None else value

    review_id: str = ""
    continuation: ReviewContinuation = Field(default_factory=ReviewContinuation)
    poll_after_seconds: int | None = None

    _settled_by_conflict: bool = PrivateAttr(default=False)

    @property
    def run_id(self) -> str:
        return self.continuation.run_id

    @property
    def settled_by_conflict(self) -> bool:
        return self._settled_by_conflict


class _ReviewHeader(_Lax):
    _retired_extra_keys: ClassVar[frozenset[str]] = frozenset(
        {
            "outcome",
            "view",
            "summary",
            "claims",
            "citations",
            "issues",
            "failures",
            "citation_issues",
            "citation_failures",
            "more_claims",
            "more_citations",
            "more_claim_locations",
        }
    )

    review_id: str = ""
    status: str = ""
    result: str | None = None
    created_at: str = ""
    completed_at: str | None = None
    language: str = "en"
    policy: ReviewPolicy = Field(default_factory=ReviewPolicy)
    stats: Stats | None = None
    credits: ReviewCredits = Field(default_factory=ReviewCredits)


class ReviewFull(_ReviewHeader, Result):
    """Canonical review response from ``GET /reviews/{review_id}``."""

    _null_warnings = field_validator("warnings", mode="before")(_none_to_list)
    _null_pending_verifiers = field_validator("pending_verifiers", mode="before")(_none_to_list)

    poll_after_seconds: int | None = None
    progress: RunProgress | None = None
    continuation: ReviewContinuation | None = None
    pending_verifiers: list[str] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    warnings: list[RunWarning] = Field(default_factory=list)
    unchecked: list[UncheckedItem] | None = None
    failure: FailureBlock | None = None


Review = ReviewFull


class ReviewListItem(_ReviewHeader):
    """Compact item for ``GET /reviews``."""

    failure: FailureBlock | None = None


class ReviewList(Result):
    """One page of reviews from ``GET /reviews``."""

    items: list[ReviewListItem] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 20


__all__ = [
    "VERDICT_TO_TRIAGE",
    "Certificate",
    "CertificateListPage",
    "CertificateStatus",
    "CertificateSummary",
    "Check",
    "CheckItemInput",
    "CheckListPage",
    "CheckResult",
    "CheckSummary",
    "CheckVerifierKind",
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
    "MathFindingDetail",
    "Position",
    "Result",
    "Review",
    "ReviewContinuation",
    "ReviewContinuationProgress",
    "ReviewContinueAccepted",
    "ReviewCredits",
    "ReviewExport",
    "ReviewExportFormat",
    "ReviewFinding",
    "ReviewFull",
    "ReviewList",
    "ReviewListItem",
    "ReviewMetadataDifference",
    "ReviewPolicy",
    "ReviewRegistered",
    "ReviewStarted",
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
    "UsageExtract",
    "Verdict",
    "VerifierKind",
    "VisualFindingDetail",
]
