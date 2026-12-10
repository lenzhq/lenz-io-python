"""Strict-deserialization contract test.

The SDK's Pydantic models use ``extra="allow"`` so customers don't
break when the server adds fields. The downside: rename misses (server
emits ``foo`` but the SDK model still expects ``foo_old``) are silent —
the old field defaults to its zero value and the new field lands in
``__pydantic_extra__`` where nobody looks.

This test walks each captured server-response payload against the
corresponding SDK model and asserts that every key in the payload
maps to a typed field (recursively, into nested models and list
items). Any unmapped key fails CI with a precise location.

Fixtures are frozen JSON in ``tests/fixtures/contract/``. They mirror
the literal response shape the server emits — capture by ``curl``
against the live API or generate via
``manage.py shell -c "from lenz.api.public_api import public_api; ..."``
from the Lenz checkout.

Cross-language guarantee: the Node SDK validates the SAME fixture
files so any drift between the two SDKs surfaces in CI.
"""

from __future__ import annotations

import json
import types
import typing
import warnings
from pathlib import Path

import pytest
from pydantic import BaseModel

from lenz_io.models import (
    AssessClaim,
    AssessResponse,
    CancelResult,
    Certificate,
    Citecheck,
    CitecheckStarted,
    ExtractedClaims,
    Position,
    ReviewAssessment,
    ReviewFull,
    ReviewIssues,
    ReviewStarted,
    TaskStatus,
    Usage,
    Verification,
    VerificationList,
    VerificationListItem,
)

# PEP 604 unions (`int | None`) produce `types.UnionType` on 3.10+, while
# `typing.Union[int, None]` produces `typing.Union`. Older 3.9 has only
# the typing form. Match against both so the walker handles either.
_UNION_ORIGINS: tuple = (typing.Union,)
if hasattr(types, "UnionType"):  # pragma: no cover  -- 3.10+
    _UNION_ORIGINS = (typing.Union, types.UnionType)

FIXTURES = Path(__file__).parent / "fixtures" / "contract"


def _unwrap_model(annotation) -> type[BaseModel] | None:
    """Return the BaseModel class inside ``annotation`` (handles Optional, Union)."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin in _UNION_ORIGINS:
        for arg in args:
            if isinstance(arg, type) and issubclass(arg, BaseModel):
                return arg
    return None


def _unwrap_list_item_model(annotation) -> type[BaseModel] | None:
    """Return the BaseModel inside ``list[Model]`` / ``list[Model] | None``."""
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin is list and args:
        return _unwrap_model(args[0])
    # Optional[list[Model]] — peel the union, then the list
    if args:
        for arg in args:
            if typing.get_origin(arg) is list:
                inner = typing.get_args(arg)
                if inner:
                    return _unwrap_model(inner[0])
    return None


# Per-field annotation overrides for dict-typed bag fields whose values
# we don't want to walk strictly. Currently empty — webhook ``result`` is
# treated as a dict[str, Any] on the dataclass side (event.result is
# ``dict[str, Any]``) and we cover its shape separately via the
# ``Verification`` walk.
_DICT_BAG_FIELDS: set[tuple[str, str]] = set()


def _check(payload, model_cls: type[BaseModel], path: str = "") -> list[str]:
    """Recursively compare ``payload`` keys to ``model_cls.model_fields``.

    Returns the list of error strings (empty when clean).
    """
    if not isinstance(payload, dict):
        return []
    fields = set(model_cls.model_fields.keys())
    payload_keys = set(payload.keys())
    extras = sorted(payload_keys - fields)
    errors: list[str] = []
    if extras:
        errors.append(f"{path or model_cls.__name__}: unknown server fields {extras} (model={model_cls.__name__})")
    for key, value in payload.items():
        if key not in fields:
            continue
        field = model_cls.model_fields[key]
        ann = field.annotation
        # Skip bag fields explicitly marked as opaque
        if (model_cls.__name__, key) in _DICT_BAG_FIELDS:
            continue
        if isinstance(value, dict):
            nested = _unwrap_model(ann)
            if nested is not None:
                errors.extend(_check(value, nested, f"{path}.{key}" if path else key))
        elif isinstance(value, list):
            inner_cls = _unwrap_list_item_model(ann)
            if inner_cls is not None:
                for i, item in enumerate(value):
                    if isinstance(item, dict):
                        errors.extend(_check(item, inner_cls, f"{path}.{key}[{i}]" if path else f"{key}[{i}]"))
    return errors


def _load(name: str) -> dict:
    path = FIXTURES / name
    return json.loads(path.read_text())


@pytest.mark.parametrize(
    "fixture_name,model_cls",
    [
        ("extract_response.json", ExtractedClaims),
        # `no_match` (a focus that nothing matched) must validate into the
        # same model with the same key set — a new status, never a new shape.
        ("extract_response_no_match.json", ExtractedClaims),
        # `locate=True`: the same model with `locations`. Same fixture as the
        # Node SDK.
        ("extract_response_located.json", ExtractedClaims),
        ("assess_single_claim.json", AssessResponse),
        ("assess_multiclaim.json", AssessResponse),
        # The list form: one row per item, Error rows in position with their
        # cause and hint. Same fixture as the Node SDK.
        ("assess_claims_list.json", AssessResponse),
        # A long text: the checked rows, and the claims past them in
        # `more_claims`. Same fixture as the Node SDK.
        ("assess_more_claims.json", AssessResponse),
        ("verify_status_completed.json", TaskStatus),
        ("verify_status_failed.json", TaskStatus),
        # A completed "No Public Record" check (`lenz_score` null, a
        # confidence band) in the three places a verification is read.
        ("verify_status_completed_no_public_record.json", TaskStatus),
        ("verifications_detail_no_public_record.json", Verification),
        ("verifications_list_no_public_record.json", VerificationList),
        # The `processing` body. Under the server's `exclude_unset` a
        # completed body has no `progress` key at all and this one has no
        # `result` — the fixtures are the two halves of that contract.
        ("verify_status_processing.json", TaskStatus),
        ("verifications_detail.json", Verification),
        # Sources with `snippet_language`: two codes (`uk`, `pt`), null, and
        # a source from an API that predates the key. Same fixture as Node.
        ("verifications_detail_snippet_language.json", Verification),
        # Both halves of the coverage contract. The server omits `coverage`
        # entirely when the feature is off (that is `verifications_detail`),
        # emits a full block with a certificate when a verdict qualifies, and
        # a full block with `reasons` and null certificate fields when it does
        # not — three shapes one optional model has to absorb.
        ("verifications_detail_covered.json", Verification),
        ("verifications_detail_uncovered.json", Verification),
        # `GET /verifications` and `GET /library` share one row shape, so one
        # fixture checks both list models.
        ("verifications_list.json", VerificationList),
        ("certificate.json", Certificate),
        ("usage.json", Usage),
        # /review: the 202 receipt, then every state of the review as the
        # server sent it (queued, partly assessed, deep-checking, completed,
        # incomplete, failed before and after reading the draft), and the
        # issues-only view. Same fixtures as the Node SDK.
        ("review_accepted.json", ReviewStarted),
        ("review_queued.json", ReviewFull),
        ("review_assessing.json", ReviewFull),
        ("review_verifying.json", ReviewFull),
        ("review_completed.json", ReviewFull),
        ("review_incomplete.json", ReviewFull),
        ("review_failed_no_claim.json", ReviewFull),
        ("review_failed_insufficient_credits.json", ReviewFull),
        ("review_completed_issues.json", ReviewIssues),
        # A deep check that found No Public Record is an issue: the review reads `issues_found`.
        ("review_completed_issues_no_public_record.json", ReviewIssues),
        # The citation check, recorded: every row pending, some running, the
        # finished review in both views, and a quote finding.
        ("review_citations_pending.json", ReviewFull),
        ("review_citations_verifying.json", ReviewFull),
        ("review_citations_completed.json", ReviewFull),
        ("review_citations_completed_issues.json", ReviewIssues),
        ("review_citations_quote.json", ReviewFull),
        # CONSTRUCTED, not recorded: the row states a live run cannot be made
        # to produce on demand (our failure with and without a finding), and
        # a supported row. Same keys as the recorded bodies.
        ("review_citations_constructed.json", ReviewFull),
        # A review with the claims and citations found past its caps, recorded.
        ("review_citations_more.json", ReviewFull),
        # A review of a draft whose claims were located: every claim row's
        # `positions` and the envelope's `more_claim_locations`. Same fixture
        # as the Node SDK.
        ("review_completed_located.json", ReviewFull),
        # A review that asked for suggested edits: a claim row's and its
        # issue's `suggested_edits`. Same fixture as the Node SDK.
        ("review_completed_suggested_edits.json", ReviewFull),
        # /citecheck, recorded: the receipt, a check of a draft's first four
        # citations, and a check of two statement-source pairs.
        ("citecheck_accepted.json", CitecheckStarted),
        ("citecheck_completed.json", Citecheck),
        ("citecheck_pairs_completed.json", Citecheck),
        ("cancel_verify_cancelled.json", CancelResult),
        ("cancel_verify_completed.json", CancelResult),
    ],
)
def test_contract_no_unknown_fields(fixture_name, model_cls):
    """Every field in the captured server response is typed in the SDK model.

    If this fails, the server emitted a field the SDK doesn't recognize.
    Either:
      - Add the field to the SDK model (when the server contract grew),
      - Or update the fixture (when the test capture is stale).

    DO NOT relax this test by allowing extras — that's exactly what the
    contract test exists to catch.
    """
    payload = _load(fixture_name)
    errors = _check(payload, model_cls)
    if errors:
        pytest.fail("\n".join([f"{fixture_name} → {model_cls.__name__}:", *errors]))
    # Sanity: model_validate also succeeds (smoke against the lax model)
    model_cls.model_validate(payload)


def test_snippet_language_on_sources():
    """`snippet_language` is a typed field on a source: a lowercase code when
    the quote is not English, null for English or unknown, and None when the
    API predates the key."""
    detail = Verification.model_validate(_load("verifications_detail_snippet_language.json"))
    assert [s.snippet_language for s in detail.sources] == [None, "uk", "pt", None]
    assert all("snippet_language" not in (s.model_extra or {}) for s in detail.sources)
    # The last source has no key at all; the first has an explicit null.
    raw = _load("verifications_detail_snippet_language.json")["sources"]
    assert "snippet_language" in raw[0] and "snippet_language" not in raw[3]
    # A response from before the field: still parses, reads None.
    older = Verification.model_validate(_load("verifications_detail.json"))
    assert older.sources and older.sources[0].snippet_language is None


def test_suggested_rewrite_is_on_every_verification_fixture():
    """The server sends `suggested_rewrite` on every verification detail: a
    string on a corrected claim, `null` otherwise. Both parse into the typed
    field, not into the extras."""
    completed = TaskStatus.model_validate(_load("verify_status_completed.json"))
    rewrite = completed.result.suggested_rewrite
    assert isinstance(rewrite, str)
    assert rewrite.startswith("Einstein's 1921 Nobel Prize in Physics was awarded")
    for name in (
        "verifications_detail.json",
        "verifications_detail_covered.json",
        "verifications_detail_uncovered.json",
    ):
        payload = _load(name)
        assert payload["suggested_rewrite"] is None
        assert Verification.model_validate(payload).suggested_rewrite is None
    webhook = _load("webhook_payload_completed.json")
    assert webhook["result"]["suggested_rewrite"] is None
    listed = VerificationList.model_validate(_load("verifications_list.json"))
    assert [(i.verdict, i.suggested_rewrite is None) for i in listed.items] == [
        ("False", False),
        ("True", True),
    ]
    assert listed.items[0].suggested_rewrite == rewrite


def test_completed_body_keeps_modified_at_null():
    """The server serialises with ``exclude_unset``, not ``exclude_none``.

    ``exclude_none`` applies recursively and would strip ``modified_at``
    whenever it is null — which is every same-day completion. If this key
    disappears from the fixture, the server changed the wrong flag.
    """
    payload = _load("verify_status_completed.json")
    assert "modified_at" in payload["result"]
    assert payload["result"]["modified_at"] is None
    # …and the unset branch fields are genuinely absent, not null.
    for absent in ("progress", "claims", "candidates", "similar_claims", "error"):
        assert absent not in payload


def test_progress_is_typed_not_a_bag():
    """`progress` was `dict[str, Any]` up to 2.10.0. It has a shape now, and
    the dict access patterns still work for one more major."""
    parsed = TaskStatus.model_validate(_load("verify_status_processing.json"))
    assert parsed.progress.step == "research"
    assert (parsed.progress.index, parsed.progress.total) == (2, 5)
    assert parsed.progress.poll_after_seconds == 5
    # Deprecated dict shim — every access pattern a dict supported.
    assert parsed.progress["step"] == "research"
    assert parsed.progress.get("step") == "research"
    assert parsed.progress.get("nope", "fallback") == "fallback"
    assert "step" in parsed.progress
    assert "model_dump" not in parsed.progress
    assert set(parsed.progress.keys()) == {
        "step",
        "index",
        "total",
        "elapsed_seconds",
        "poll_after_seconds",
    }
    assert dict(parsed.progress)["index"] == 2


def test_progress_defaults_to_empty_on_a_terminal_body():
    """A completed body carries no `progress` key, and reading it must not
    raise for anyone who kept the old `.get("step")` call."""
    parsed = TaskStatus.model_validate(_load("verify_status_completed.json"))
    assert parsed.progress.step == ""
    assert parsed.progress.get("step") == ""
    assert parsed.progress.index is None


def test_webhook_payload_completed_walks_result_as_verification():
    """The webhook ``result`` field is typed as ``dict[str, Any]`` on the
    dataclass side, but its server contents match ``Verification`` exactly.
    Walk it via Verification to catch verdict-block shape drift."""
    payload = _load("webhook_payload_completed.json")
    # Top-level dataclass fields (event, task_id, etc.) are positional;
    # only assert the result block is Verification-shaped.
    result = payload.get("result") or {}
    errors = _check(result, Verification, "result")
    if errors:
        pytest.fail("\n".join(["webhook_payload_completed.json → Verification:", *errors]))


def test_extract_located_positions_index_the_text_as_sent():
    """``start``/``end`` are code-point offsets into the text as sent, so a
    Python slice recovers the passage. The fixture's text opens with an
    emoji (one code point, two UTF-16 units): a UTF-16 or byte offset would
    be off here."""
    payload = _load("extract_response_located.json")
    parsed = ExtractedClaims.model_validate(payload)
    assert parsed.locations is not None
    assert [loc.claim for loc in parsed.locations] == parsed.identified_claims
    text = parsed.original_input
    for loc in parsed.locations:
        assert loc.positions
        for pos in loc.positions:
            assert pos.start is not None and pos.end is not None
            # In bounds first: a slice silently clamps an end past the text.
            assert 0 <= pos.start < pos.end <= len(text)
            assert text[pos.start : pos.end] == pos.text


def test_extract_result_exposes_language():
    """``language`` is the code the claims are written in; a body without it
    (a replay stored before the API sent it) reads as ``None``."""
    payload = _load("extract_response_located.json")
    assert ExtractedClaims.model_validate(payload).language == "en"
    del payload["language"]
    assert ExtractedClaims.model_validate(payload).language is None


def test_review_located_positions_span_their_passage():
    """Each review claim position is a half-open code-point span whose
    length is the passage's, for the claim rows and ``more_claim_locations``
    alike (one ``ClaimLocation`` per ``more_claims`` string, same order)."""
    payload = _load("review_completed_located.json")
    assert "more_claim_locations" in payload and "more_claim_positions" not in payload
    parsed = ReviewFull.model_validate(payload)
    assert parsed.more_claims is not None and parsed.more_claim_locations is not None
    assert [loc.claim for loc in parsed.more_claim_locations] == parsed.more_claims
    groups = [c.positions for c in parsed.claims] + [loc.positions for loc in parsed.more_claim_locations]
    assert groups and all(g for g in groups)
    for group in groups:
        assert group is not None
        for pos in group:
            assert pos.start is not None and pos.end is not None and pos.text is not None
            assert 0 <= pos.start < pos.end
            assert pos.end - pos.start == len(pos.text)


def test_a_citation_position_is_the_same_position_without_text():
    """A citation's ``position`` is the one ``Position`` model: offsets set,
    ``text`` null (the row carries the statement)."""
    parsed = ReviewFull.model_validate(_load("review_citations_completed.json"))
    positions = [c.position for c in parsed.citations if c.position is not None]
    positions += [i.position for i in parsed.citation_issues if i.position is not None]
    positions += [m.position for m in parsed.more_citations or [] if m.position is not None]
    assert positions
    for pos in positions:
        assert isinstance(pos, Position)
        assert pos.start is not None and pos.end is not None and pos.text is None


def test_assess_multiclaim_round_trips():
    """Sanity-check the model can re-emit JSON that round-trips through
    the schema. Distinct from the strict check above — this verifies
    serialization, not just validation."""
    payload = _load("assess_multiclaim.json")
    parsed = AssessResponse.model_validate(payload)
    assert len(parsed.claims) == 3
    assert parsed.claims[0].verdict == "True"
    assert parsed.claims[0].confidence == "high"
    assert parsed.claims[0].verification_url is not None


def test_assess_claims_list_rows_carry_cause_and_hint():
    """The list form's per-row fields: a plain verdict row has all four
    empty, a compound row lists the rest under ``identified_claims`` with a
    hint, and an Error row names its cause and what to send next — every row
    in the position it was sent."""
    payload = _load("assess_claims_list.json")
    parsed = AssessResponse.model_validate(payload)
    assert parsed.error is None
    assert [c.verdict for c in parsed.claims] == ["True", "Mixed", "Error", "Error"]

    plain, compound, no_claim, timed_out = parsed.claims
    assert plain.error_code is None
    assert plain.candidate_claims == []
    assert plain.identified_claims == []
    assert plain.hint is None

    assert compound.identified_claims == ["Bilingual children learn to read later than monolingual peers."]
    assert compound.hint  # a compound item carries a hint about the rest

    assert no_claim.error_code == "no_claim"
    assert no_claim.candidate_claims == []
    assert no_claim.hint

    assert timed_out.error_code == "timeout"
    assert timed_out.candidate_claims == []
    assert timed_out.hint


@pytest.mark.parametrize(
    ("model_cls", "field"),
    [
        (ExtractedClaims, "candidate_claims"),
        (AssessClaim, "candidate_claims"),
        (AssessResponse, "candidate_claims"),
        (TaskStatus, "candidates"),
        (TaskStatus, "similar_claims"),
    ],
)
def test_retired_reading_lists_are_deprecated_in_the_schema_only(model_cls, field):
    """Retired reading lists, always ``[]`` (or absent) on the wire. The
    models keep them until their removal. They are marked deprecated in the JSON schema only:
    ``Field(deprecated=True)`` would make pydantic warn on every attribute
    read, and the contract walker above reads every one."""
    assert model_cls.model_json_schema()["properties"][field].get("deprecated") is True
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert getattr(model_cls(), field) == []


def test_deprecated_status_lists_default_empty_when_absent():
    """The API no longer sends ``candidates`` or ``similar_claims``; a body
    without them reads both as ``[]``."""
    parsed = TaskStatus.model_validate({"status": "needs_input", "reason": "multi_claim", "claims": [{"text": "A"}]})
    assert parsed.candidates == []
    assert parsed.similar_claims == []


# ── Error envelopes ─────────────────────────────────────────────────────────
# The 402/429 bodies are part of the wire contract too, and drift between the
# two SDKs' error mapping is exactly what this file exists to catch. Node
# validates the SAME fixture files in test/contract.test.ts.


def test_quota_402_envelope_maps_every_field():
    from lenz_io.errors import LenzQuotaExceededError, map_response_to_error

    fixture = _load("error_quota_402.json")
    err = map_response_to_error(402, json.dumps(fixture), {})

    assert isinstance(err, LenzQuotaExceededError)
    assert err.message == fixture["detail"]
    assert err.code == fixture["code"]
    assert err.upgrade_url == fixture["upgrade_url"]
    assert err.remaining == fixture["remaining"]
    assert err.resets_at == fixture["resets_at"]
    # The pool behind the capability figure, and this call's price in credits.
    # The server's `credits_remaining` lands on `credit_balance`: the SDK's
    # own `credits_remaining` is an older deprecated alias of `remaining`, in
    # the capability's unit, and keeps that meaning.
    assert err.credit_balance == fixture["credits_remaining"]
    assert err.cost == fixture["cost"]

    # Every key the server sends must be consumed by a typed field or
    # deliberately skipped — an unhandled key means the mapper drifted.
    # `doc_url` is intentionally not mapped: the SDK sets its own doc_url from
    # the status table so the link is right even against an older server.
    handled = {
        "detail",
        "code",
        "upgrade_url",
        "remaining",
        "credits_remaining",
        "cost",
        "resets_at",
        "requested",
        "doc_url",
    }
    assert not set(fixture) - handled


def test_rate_limit_429_envelope_maps_every_field():
    from lenz_io.errors import LenzRateLimitError, map_response_to_error

    fixture = _load("error_rate_limit_429.json")
    err = map_response_to_error(429, json.dumps(fixture), {})

    assert isinstance(err, LenzRateLimitError)
    assert err.message == fixture["detail"]
    assert err.code == fixture["code"]
    assert err.limit == fixture["limit"]
    assert err.reset_in_seconds == fixture["reset_in_seconds"]
    assert err.retry_after == fixture["reset_in_seconds"]
    # upgrade_url is on 429 too — the daily /extract cap is lifted by a plan.
    assert err.upgrade_url == fixture["upgrade_url"]

    handled = {"detail", "code", "limit", "reset_in_seconds", "upgrade_url", "doc_url"}
    assert not set(fixture) - handled


@pytest.mark.parametrize(
    "fixture_name,expected_code,expected_retry_after",
    [
        ("error_upstream_unavailable_503.json", "upstream_unavailable", 90),
        ("error_capacity_503.json", "capacity", 105),
    ],
)
def test_unavailable_503_envelope_maps_every_field(fixture_name, expected_code, expected_retry_after):
    """The two 503 shapes (provider exhaustion on the sync endpoints; the
    admission-control shed on /verify) map to LenzUpstreamUnavailableError —
    a LenzAPIError subclass so existing handlers keep catching it."""
    from lenz_io.errors import LenzAPIError, LenzUpstreamUnavailableError, map_response_to_error

    fixture = _load(fixture_name)
    err = map_response_to_error(503, json.dumps(fixture), {})

    assert isinstance(err, LenzUpstreamUnavailableError)
    assert isinstance(err, LenzAPIError)
    assert err.message == fixture["detail"]
    assert err.code == expected_code
    assert err.retry_after == expected_retry_after
    assert err.body == fixture

    handled = {"detail", "code", "retry_after", "doc_url"}
    assert not set(fixture) - handled


def test_purged_410_envelope_maps_every_field():
    """A verification its account's retention period removed. Only the
    ``purged`` code makes a 410 a LenzGoneError."""
    from lenz_io.errors import LenzGoneError, map_response_to_error

    fixture = _load("error_purged_410.json")
    err = map_response_to_error(410, json.dumps(fixture), {})

    assert isinstance(err, LenzGoneError)
    assert err.status_code == 410
    assert err.message == fixture["detail"]
    assert err.code == fixture["code"] == "purged"
    assert err.purged_at == fixture["purged_at"]
    assert err.body == fixture

    handled = {"detail", "code", "purged_at"}
    assert not set(fixture) - handled


def test_webhook_payload_failed_maps_every_field():
    """Every key of the failed-event payload is consumed by a typed
    VerificationFailed attribute (or is one of the always-present-but-null
    payload slots that belong to the other events)."""
    import dataclasses

    from lenz_io.webhooks import VerificationFailed, _build_event

    payload = _load("webhook_payload_failed.json")
    event = _build_event(payload)
    assert isinstance(event, VerificationFailed)
    assert event.error == payload["error"]
    assert event.failure_class == payload["failure_class"]
    assert event.retryable is payload["retryable"]
    assert event.status == "failed"

    typed = {f.name for f in dataclasses.fields(VerificationFailed)}
    # `result` / `needs_input` ride as null on the failed event — the wire
    # payload has one field set per event kind.
    handled = typed | {"result", "needs_input"}
    assert not set(payload) - handled


def test_assess_rows_carry_the_reviewers_notes():
    """``rationale`` and ``dissent`` are optional strings on every row: a
    verdict row carries a rationale, a dissent only sometimes, and an Error
    row carries neither."""
    parsed = AssessResponse.model_validate(_load("assess_claims_list.json"))
    plain, compound, no_claim, timed_out = parsed.claims

    assert plain.rationale and plain.dissent is None
    assert compound.rationale and compound.dissent
    for row in (no_claim, timed_out):
        assert row.rationale is None and row.dissent is None


def test_assess_lists_the_claims_past_the_ones_checked():
    """A single text that makes more claims than one call checks: the
    checked rows, then the rest under ``more_claims``, ready to send back as
    ``claims``. A response without the key (the list form before it, an
    older server) reads ``[]``."""
    parsed = AssessResponse.model_validate(_load("assess_more_claims.json"))
    assert len(parsed.claims) == 2
    assert parsed.more_claims == [
        "Kaleva Energy's Kuopio plant opened in 1967.",
        "Kaleva Energy's Lahti plant employed 249 people at the end of 2025.",
    ]
    assert AssessResponse.model_validate(_load("assess_single_claim.json")).more_claims == []


def test_assess_rows_without_the_notes_still_parse():
    """A response stored before the API gained the two fields is replayed
    as it was stored, so a row can carry neither key: both read ``None``."""
    parsed = AssessResponse.model_validate(_load("assess_single_claim.json"))
    assert parsed.claims
    for row in parsed.claims:
        assert "rationale" not in row.model_fields_set
        assert row.rationale is None and row.dissent is None


@pytest.mark.parametrize("fixture_name", ["review_webhook_completed.json", "review_webhook_failed.json"])
def test_review_webhook_payload_is_fully_typed(fixture_name):
    """Every top-level key of a ``review.*`` delivery lands on a typed field
    of ``ReviewEvent`` (or on the base event), and the embedded ``review`` is
    the ``ReviewFull`` body, walked strictly."""
    import dataclasses

    from lenz_io.webhooks import ReviewEvent

    payload = _load(fixture_name)
    typed = {f.name for f in dataclasses.fields(ReviewEvent)} - {"raw"}
    assert sorted(set(payload) - typed) == []
    errors = _check(payload["review"], ReviewFull, "review")
    if errors:
        pytest.fail("\n".join(errors))


def test_assess_rows_carry_searched_pages():
    """``searched_pages`` is the pages the reviewers looked at, as title and
    link: a list on every row, ``[]`` on a failed one."""
    parsed = AssessResponse.model_validate(_load("assess_claims_list.json"))
    plain, compound, no_claim, timed_out = parsed.claims

    assert [(p.title, p.url) for p in plain.searched_pages] == [
        ("Boiling point", "https://en.wikipedia.org/wiki/Boiling_point"),
        ("Phase transitions", "https://openstax.org/books/chemistry-2e/pages/10-3-phase-transitions"),
    ]
    assert len(compound.searched_pages) == 1
    for row in (no_claim, timed_out):
        assert row.searched_pages == []


def test_assess_rows_without_searched_pages_still_parse():
    """A response stored before the API added the key is replayed as stored:
    the row reads an empty list."""
    parsed = AssessResponse.model_validate(_load("assess_single_claim.json"))
    assert parsed.claims
    for row in parsed.claims:
        assert "searched_pages" not in row.model_fields_set
        assert row.searched_pages == []


def test_review_rows_carry_searched_pages():
    """A review's quick check carries the same list as an /assess row, and a
    review body from before the field reads an empty one."""
    page = {"title": "Tower history", "url": "https://tower.example/history"}
    with_pages = ReviewAssessment.model_validate({"status": "completed", "verdict": "False", "searched_pages": [page]})
    assert [(p.title, p.url) for p in with_pages.searched_pages] == [(page["title"], page["url"])]
    assert ReviewAssessment.model_validate({"status": "completed", "verdict": "True"}).searched_pages == []


def test_verification_carries_url_and_tolerates_absence():
    """``url`` carries the address of the verification's page on lenz.io on both
    ``Verification`` and ``VerificationListItem``, reads ``None`` when ``null``
    or omitted (on older stored responses), and passes through completed
    webhook events."""
    from lenz_io.webhooks import VerificationCompleted, _build_event

    detail = Verification.model_validate(_load("verifications_detail.json"))
    assert detail.url == "https://lenz.io/c/water-boils-at-100c-at-sea-level-a1b2c3d4"

    status = TaskStatus.model_validate(_load("verify_status_completed.json"))
    assert isinstance(status.result, Verification)
    assert status.result.url == "https://lenz.io/c/albert-einstein-won-the-1921-nobel-prize-in-physics-a1b2c3d4"

    listing = VerificationList.model_validate(_load("verifications_list.json"))
    assert listing.items[0].url == "https://lenz.io/c/albert-einstein-won-the-1921-nobel-prize-in-physics-a1b2c3d4"
    assert listing.items[1].url == "https://lenz.io/c/water-boils-at-100c-at-sea-level-e5f6a7b8"

    event = _build_event(_load("webhook_payload_completed.json"))
    assert isinstance(event, VerificationCompleted)
    assert event.result["url"] == "https://lenz.io/c/sample-claim-text-a1b2c3d4"

    detail_null = _load("verifications_detail.json")
    detail_null["url"] = None
    assert Verification.model_validate(detail_null).url is None

    item_null = _load("verifications_list.json")["items"][0]
    item_null["url"] = None
    assert VerificationListItem.model_validate(item_null).url is None

    detail_raw = _load("verifications_detail.json")
    detail_raw.pop("url", None)
    without_url = Verification.model_validate(detail_raw)
    assert without_url.url is None

    item_raw = _load("verifications_list.json")["items"][0]
    item_raw.pop("url", None)
    item_without_url = VerificationListItem.model_validate(item_raw)
    assert item_without_url.url is None


def test_unified_fact_check_contract():
    """``FactFindingDetail``, ``FindingStatus``, ``Finding.status``, ``EscalationPolicy.max_checks``,
    and ``Check`` match the unified stage-agnostic fact-check schema."""
    from lenz_io.models import Check, EscalationPolicy, FactFindingDetail, Finding, FindingStatus

    assert typing.get_args(FindingStatus) == ("completed", "failed")
    assert set(FactFindingDetail.model_fields.keys()) == {"sources", "sources_researched", "url", "coverage"}
    assert Finding().status == "completed"
    assert EscalationPolicy().max_checks is None
    assert EscalationPolicy.model_validate({"max_checks": 40}).max_checks == 40

    # _Lax still tolerates retired wire keys from older responses without raising.
    legacy_detail = FactFindingDetail.model_validate(
        {
            "depth": "deep",
            "lenz_score": 2,
            "verification_id": "v_old",
            "url": "https://lenz.io/c/v_old",
            "sources": [{"title": "Example", "url": "https://example.com", "source_name": "Example"}],
        }
    )
    assert legacy_detail.url == "https://lenz.io/c/v_old"
    assert legacy_detail.sources_researched is None
    assert len(legacy_detail.sources) == 1

    check_payload = {
        "check_id": "chk_unified_1",
        "verifier": "fact",
        "status": "completed",
        "outcome": "issues_found",
        "created_at": "2026-10-12T10:00:00Z",
        "completed_at": "2026-10-12T10:00:12Z",
        "language": "en",
        "poll_after_seconds": None,
        "credits": {"charged": 1},
        "findings": [
            {
                "index": 0,
                "review_index": 0,
                "verifier": "fact",
                "status": "completed",
                "is_issue": True,
                "statement": "The EU AI Act took effect in March 2024.",
                "positions": [{"start": 0, "end": 40, "text": "The EU AI Act took effect in March 2024."}],
                "verdict": "Inaccurate",
                "confidence": "high",
                "rationale": "The EU AI Act entered into force on 1 August 2024.",
                "suggestion": {
                    "rewrite": "The EU AI Act entered into force on 1 August 2024.",
                    "edits": [],
                },
                "fact": {
                    "sources": [
                        {
                            "title": "Regulation (EU) 2024/1689",
                            "url": "https://eur-lex.europa.eu/eli/reg/2024/1689/oj",
                            "source_name": "EUR-Lex",
                        }
                    ],
                    "url": "https://lenz.io/c/v_12345678",
                },
                "citation": None,
                "failure": None,
            }
        ],
        "failure": None,
    }
    errors = _check(check_payload, Check)
    assert errors == []
    parsed = Check.model_validate(check_payload)
    assert parsed.findings[0].review_index == 0
    assert parsed.findings[0].fact is not None
    assert parsed.findings[0].fact.url == "https://lenz.io/c/v_12345678"
