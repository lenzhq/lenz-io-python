"""Unit tests for canonical 2027-02-01 findings, unified 5-verdict scale,
extracted statements, /check endpoints, and check.* webhooks.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import get_args

import pytest
import respx
from pydantic import ValidationError

import lenz_io
from lenz_io import (
    VERDICT_TO_TRIAGE,
    AsyncLenz,
    Check,
    CheckEvent,
    CheckFailed,
    CheckFailedError,
    CheckResult,
    CheckTimeout,
    CheckTimeoutError,
    CheckWebhookPayload,
    CitationCited,
    CitationFindingDetail,
    CitationRegistry,
    CitationSourcePage,
    Coverage,
    ExtractedClaims,
    ExtractedStatement,
    ExtractOut,
    ExtractResult,
    FactFindingDetail,
    Failure,
    Finding,
    FindingStatus,
    FindingTriage,
    FindingVerdict,
    Lenz,
    LenzUsageError,
    LenzWebhooks,
    Position,
    ReviewEvent,
    ReviewFinding,
    ReviewFull,
    ReviewList,
    ReviewListItem,
    ReviewMetadataDifference,
    ReviewRegistered,
    RunProgress,
    RunResult,
    RunStatus,
    RunWarning,
    Stats,
    SuggestedEditItem,
    Suggestion,
    UncheckedItem,
    Verdict,
    VerifierKind,
    models,
    parse_webhook,
)
from lenz_io.webhooks import SIGNATURE_HEADER, _sign


def _sample_fact_finding_dict() -> dict:
    return {
        "index": 0,
        "item_id": "itm_fact_00000001",
        "verifier": "fact",
        "status": "completed",
        "triage": "fix",
        "statement": "The EU AI Act took effect in March 2024.",
        "positions": [{"start": 0, "end": 40, "text": "The EU AI Act took effect in March 2024."}],
        "verdict": "Contradicted",
        "confidence": "high",
        "rationale": "The EU AI Act entered into force on 1 August 2024.",
        "suggestion": {
            "rewrite": "The EU AI Act entered into force on 1 August 2024.",
            "edits": [
                {
                    "start": 14,
                    "end": 39,
                    "text": "took effect in March 2024",
                    "replacement": "entered into force on 1 August 2024",
                }
            ],
        },
        "fact": {
            "url": "https://lenz.io/workbench/v_12345678",
            "sources": [
                {
                    "title": "Regulation (EU) 2024/1689",
                    "url": "https://eur-lex.europa.eu/eli/reg/2024/1689/oj",
                    "source_name": "EUR-Lex",
                }
            ],
        },
        "citation": None,
        "failure": None,
    }


def _sample_citation_finding_dict() -> dict:
    return {
        "index": 1,
        "item_id": "itm_cit_00000002",
        "verifier": "citation",
        "status": "completed",
        "triage": "fix",
        "statement": "Diamond sensors measure temperature in a living cell.",
        "positions": [{"start": 41, "end": 94, "text": None}],
        "verdict": "Partly contradicted",
        "confidence": None,
        "rationale": "The cited paper reports a different year.",
        "suggestion": None,
        "fact": None,
        "citation": {
            "cited": {
                "reference": "Kucsko et al. (2015)",
                "url": None,
                "doi": "10.1038/nature12373",
                "quotes": [],
            },
            "source": {
                "url": "https://doi.org/10.1038/nature12373",
                "title": "Nanometre-scale thermometry in a living cell",
                "published_date": "2013-07-31",
                "language": "en",
                "version": "published",
                "read": "full",
            },
            "reason": "metadata_mismatch",
            "snippet": "We demonstrate nanometre-scale thermometry in living cells.",
            "missing_quote": None,
            "registry": {
                "registered": {
                    "title": "Nanometre-scale thermometry in a living cell",
                    "authors": ["Kucsko", "Maurer"],
                    "year": 2013,
                    "journal": "Nature",
                },
                "differences": [{"field": "year", "cited": "2015", "registered": "2013"}],
            },
            "hint": None,
        },
        "failure": None,
    }


def test_exported_aliases_and_unified_verdict_scale() -> None:
    assert ReviewFinding is Finding
    assert ExtractResult is ExtractedClaims
    assert ExtractOut is ExtractedClaims
    assert CheckResult is Check
    assert CheckEvent is CheckWebhookPayload
    assert CheckFailedError is CheckFailed
    assert CheckTimeoutError is CheckTimeout
    assert get_args(Verdict) == (
        "Supported",
        "Partly supported",
        "Partly contradicted",
        "Contradicted",
        "Insufficient evidence",
    )
    assert get_args(FindingVerdict) == (
        "Supported",
        "Partly supported",
        "Partly contradicted",
        "Contradicted",
        "Insufficient evidence",
        "Not checked",
    )
    assert VERDICT_TO_TRIAGE == {
        "Supported": "ok",
        "Partly supported": "review",
        "Partly contradicted": "fix",
        "Contradicted": "fix",
        "Insufficient evidence": "review",
        "Not checked": "not_checked",
    }
    assert VerifierKind is not None
    assert FindingStatus is not None
    assert ReviewRegistered is not None
    assert ReviewMetadataDifference is not None
    assert Failure is not None


def test_review_findings_models_parse_fact_and_citation_details() -> None:
    payload = {
        "review_id": "rev_abc123",
        "status": "completed",
        "result": "issues_found",
        "created_at": "2027-02-01T10:00:00Z",
        "completed_at": "2027-02-01T10:02:00Z",
        "language": "en",
        "poll_after_seconds": None,
        "policy": {"max_checks": 25, "verifiers": ["fact", "citation"], "suggest_edits": True},
        "credits": {"charged": 12},
        "findings": [_sample_fact_finding_dict(), _sample_citation_finding_dict()],
        "failure": None,
    }
    full = ReviewFull.model_validate(payload)
    assert len(full.findings) == 2

    f0 = full.findings[0]
    assert isinstance(f0, Finding)
    assert f0.verifier == "fact"
    assert f0.status == "completed"
    assert f0.triage == "fix"
    assert f0.flagged is True
    assert f0.verdict == "Contradicted"
    assert isinstance(f0.suggestion, Suggestion)
    assert f0.suggestion.rewrite == "The EU AI Act entered into force on 1 August 2024."
    assert len(f0.suggestion.edits) == 1
    assert isinstance(f0.suggestion.edits[0], SuggestedEditItem)
    assert f0.suggestion.edits[0].replacement == "entered into force on 1 August 2024"
    assert isinstance(f0.fact, FactFindingDetail)
    assert set(FactFindingDetail.model_fields.keys()) == {"sources", "sources_researched", "url", "coverage"}
    assert f0.fact.coverage is None
    assert f0.fact.sources_researched is None
    assert f0.fact.url == "https://lenz.io/workbench/v_12345678"
    assert len(f0.fact.sources) == 1
    assert f0.fact.sources[0].source_name == "EUR-Lex"
    assert Finding().status == "completed"

    f1 = full.findings[1]
    assert f1.verifier == "citation"
    assert f1.verdict == "Partly contradicted"
    assert f1.effective_triage == "fix"
    assert isinstance(f1.citation, CitationFindingDetail)
    assert isinstance(f1.citation.cited, CitationCited)
    assert f1.citation.cited.doi == "10.1038/nature12373"
    assert isinstance(f1.citation.source, CitationSourcePage)
    assert f1.citation.source.version == "published"
    assert isinstance(f1.citation.registry, CitationRegistry)
    assert f1.citation.registry.registered is not None
    assert f1.citation.registry.registered.year == 2013
    assert len(f1.citation.registry.differences) == 1
    assert f1.citation.registry.differences[0].field == "year"


def test_fact_finding_coverage_present_null_and_absent() -> None:
    covered = _sample_fact_finding_dict()
    covered["fact"] = {
        **covered["fact"],
        "coverage": {
            "status": "covered",
            "reasons": [],
            "certificate_id": "cert_abc123",
            "certificate_url": "https://lenz.io/certificates/cert_abc123",
            "as_of": "2027-02-01T10:00:00Z",
            "currency": "EUR",
            "cap": 10000,
            "aggregate": 500000,
            "terms_version": "v5",
        },
    }
    f = Finding.model_validate(covered)
    assert f.fact is not None and isinstance(f.fact.coverage, Coverage)
    assert f.fact.coverage.status == "covered"
    assert f.fact.coverage.certificate_id == "cert_abc123"
    assert f.fact.coverage.cap == 10000
    assert f.fact.coverage.currency == "EUR"

    uncovered = _sample_fact_finding_dict()
    uncovered["fact"] = {
        **uncovered["fact"],
        "coverage": {"status": "uncovered", "reasons": ["low_confidence"]},
    }
    fu = Finding.model_validate(uncovered)
    assert fu.fact is not None and fu.fact.coverage is not None
    assert fu.fact.coverage.status == "uncovered"
    assert fu.fact.coverage.reasons == ["low_confidence"]
    assert fu.fact.coverage.certificate_id is None

    null_cov = _sample_fact_finding_dict()
    null_cov["fact"] = {**null_cov["fact"], "coverage": None}
    assert Finding.model_validate(null_cov).fact.coverage is None  # type: ignore[union-attr]

    absent = _sample_fact_finding_dict()
    assert "coverage" not in absent["fact"]
    assert Finding.model_validate(absent).fact.coverage is None  # type: ignore[union-attr]


def test_fact_finding_sources_researched_present_zero_null_and_absent() -> None:
    present = _sample_fact_finding_dict()
    present["fact"] = {**present["fact"], "sources_researched": 24}
    fp = Finding.model_validate(present)
    assert fp.fact is not None and fp.fact.sources_researched == 24
    assert FactFindingDetail.model_validate(fp.fact.model_dump()).sources_researched == 24

    zero = FactFindingDetail.model_validate({"sources": [], "sources_researched": 0})
    assert zero.sources_researched == 0
    assert zero.model_dump(exclude_none=True)["sources_researched"] == 0

    null_val = _sample_fact_finding_dict()
    null_val["fact"] = {**null_val["fact"], "sources_researched": None}
    assert Finding.model_validate(null_val).fact.sources_researched is None  # type: ignore[union-attr]

    assert FactFindingDetail().sources_researched is None
    assert "sources_researched" not in FactFindingDetail().model_dump(exclude_none=True)

    with pytest.raises(ValidationError):
        FactFindingDetail.model_validate({"sources_researched": 24.5})


def test_check_response_carries_fact_coverage(any_client) -> None:
    finding = _sample_fact_finding_dict()
    finding["fact"] = {
        **finding["fact"],
        "coverage": {"status": "covered", "reasons": [], "certificate_id": "cert_1"},
    }
    body = {
        "check_id": "chk_cov",
        "verifier": "fact",
        "status": "completed",
        "result": "issues_found",
        "created_at": "2027-02-01T10:00:00Z",
        "completed_at": "2027-02-01T10:00:05Z",
        "findings": [finding],
        "credits": {"charged": 1},
    }
    with respx.mock(base_url="https://lenz.io/api/v1") as mock:
        mock.post("/check").respond(200, json=body)
        with any_client.make(api_key="lenz_" + "a" * 32) as client:
            result = client.check(items=["The EU AI Act took effect in March 2024."], verifier="fact")
    assert result.findings[0].fact is not None
    assert result.findings[0].fact.coverage is not None
    assert result.findings[0].fact.coverage.certificate_id == "cert_1"


def test_review_and_webhook_carry_fact_coverage(any_client) -> None:
    finding = _sample_fact_finding_dict()
    finding["fact"] = {
        **finding["fact"],
        "coverage": {
            "status": "covered",
            "reasons": [],
            "certificate_id": "cert_rev_1",
            "currency": "EUR",
            "cap": 10000,
        },
    }
    review_body = {
        "review_id": "rev_cov",
        "status": "completed",
        "result": "issues_found",
        "created_at": "2027-02-01T10:00:00Z",
        "completed_at": "2027-02-01T10:01:00Z",
        "findings": [finding],
        "credits": {"charged": 1},
    }
    with respx.mock(base_url="https://lenz.io/api/v1") as mock:
        mock.get("/reviews/rev_cov").respond(200, json=review_body)
        with any_client.make(api_key="lenz_" + "a" * 32) as client:
            rev = client.get_review("rev_cov")
    assert rev.findings[0].fact is not None
    assert rev.findings[0].fact.coverage is not None
    assert rev.findings[0].fact.coverage.certificate_id == "cert_rev_1"

    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    wh_payload = json.dumps(
        {
            "event": "review.completed",
            "event_id": "evt_rev_cov",
            "delivered_at": now_iso,
            "review_id": "rev_cov",
            "status": "completed",
            "review": review_body,
        }
    ).encode("utf-8")
    secret = "whsec_test_secret_1234567890"
    event = LenzWebhooks(secret=secret).parse(wh_payload, headers={SIGNATURE_HEADER: _sign(wh_payload, secret)})
    assert isinstance(event, ReviewEvent)
    assert event.review is not None
    assert event.review.findings[0].fact is not None
    assert event.review.findings[0].fact.coverage is not None
    assert event.review.findings[0].fact.coverage.certificate_id == "cert_rev_1"


def test_extract_statements(any_client) -> None:
    payload = {
        "status": "ready",
        "statements": [
            {
                "statement": "Alpha rose 5% in 2024.",
                "positions": [{"start": 0, "end": 22, "text": "Alpha rose 5% in 2024."}],
            },
            {
                "statement": "Beta launched in Berlin.",
                "positions": [{"start": 23, "end": 47, "text": "Beta launched in Berlin."}],
            },
        ],
        "language": "en",
    }
    with respx.mock(base_url="https://lenz.io/api/v1") as mock:
        mock.post("/extract").respond(200, json=payload)
        with any_client.make(api_key="lenz_" + "a" * 32) as client:
            out = client.extract(text="Alpha rose 5% in 2024. Beta launched in Berlin.", locate=True)

    assert isinstance(out, ExtractResult)
    assert len(out.statements) == 2
    assert isinstance(out.statements[0], ExtractedStatement)
    assert out.statements[0].statement == "Alpha rose 5% in 2024."
    assert out.statements[0].positions is not None
    assert out.statements[0].positions[0].start == 0
    assert not hasattr(out, "claims")


@pytest.mark.parametrize("value", [1, 45, 100, 200])
def test_review_sends_max_checks_and_boundary_values(any_client, value: int) -> None:
    with respx.mock(base_url="https://lenz.io/api/v1") as mock:
        route = mock.post("/review").respond(202, json={"review_id": "rev_1", "status": "queued"})
        with any_client.make(api_key="lenz_" + "a" * 32) as client:
            started = client.review("Draft text.", max_checks=value, verifiers=["fact", "citation"], suggest_edits=True)
    assert started.review_id == "rev_1"
    sent = json.loads(route.calls.last.request.content)
    assert sent["max_checks"] == value
    assert sent["verifiers"] == ["fact", "citation"]
    assert sent["suggest_edits"] is True
    assert "escalate" not in sent


@pytest.mark.parametrize("value", [1, 75, 100, 200])
def test_review_file_sends_max_checks_form_field(any_client, value: int) -> None:
    with respx.mock(base_url="https://lenz.io/api/v1") as mock:
        route = mock.post("/review/file").respond(202, json={"review_id": "rev_file_1", "status": "queued"})
        with any_client.make(api_key="lenz_" + "a" * 32) as client:
            started = client.review_file(b"%PDF-1.4 fake", filename="draft.pdf", max_checks=value)
    assert started.review_id == "rev_file_1"
    content = route.calls.last.request.content
    assert f'name="max_checks"\r\n\r\n{value}'.encode() in content


def test_review_and_wait_and_review_file_and_wait_forward_max_checks(any_client) -> None:
    done_body = {
        "review_id": "rev_wait_1",
        "status": "completed",
        "result": "clean",
        "created_at": "2027-02-01T10:00:00Z",
        "completed_at": "2027-02-01T10:01:00Z",
        "language": "en",
        "policy": {"max_checks": 10},
        "credits": {"charged": 0},
        "findings": [],
        "failure": None,
    }
    with respx.mock(base_url="https://lenz.io/api/v1") as mock:
        post_review = mock.post("/review").respond(202, json={"review_id": "rev_wait_1", "status": "queued"})
        post_file = mock.post("/review/file").respond(202, json={"review_id": "rev_wait_1", "status": "queued"})
        mock.get("/reviews/rev_wait_1").respond(200, json=done_body)
        with any_client.make(api_key="lenz_" + "a" * 32) as client:
            res = client.review_and_wait("Draft text.", max_checks=10)
            assert res.review_id == "rev_wait_1"
            assert json.loads(post_review.calls.last.request.content)["max_checks"] == 10

            res_file = client.review_file_and_wait(b"%PDF-1.4 fake", filename="draft.pdf", max_checks=200)
            assert res_file.review_id == "rev_wait_1"
            assert b'name="max_checks"\r\n\r\n200' in post_file.calls.last.request.content


@pytest.mark.parametrize("bad_value", [0, -1, True])
def test_review_max_checks_validation(any_client, bad_value: object) -> None:
    with any_client.make(api_key="lenz_" + "a" * 32) as client:
        with pytest.raises(LenzUsageError) as exc_info:
            client.review("Draft text.", max_checks=bad_value)  # type: ignore[arg-type]
        assert exc_info.value.code == "invalid_argument"
        assert exc_info.value.param == "max_checks"

        with pytest.raises(LenzUsageError) as exc_info2:
            client.review_file(b"%PDF-1.4 fake", filename="draft.pdf", max_checks=bad_value)  # type: ignore[arg-type]
        assert exc_info2.value.code == "invalid_argument"
        assert exc_info2.value.param == "max_checks"


def test_check_get_check_and_cancel_check(any_client) -> None:
    completed_body = {
        "check_id": "chk_123",
        "verifier": "fact",
        "status": "completed",
        "result": "issues_found",
        "created_at": "2027-02-01T10:00:00Z",
        "completed_at": "2027-02-01T10:00:12Z",
        "language": "en",
        "credits": {"charged": 1},
        "findings": [_sample_fact_finding_dict()],
        "failure": None,
    }
    cancelled_body = {
        **completed_body,
        "status": "cancelled",
        "result": None,
        "completed_at": "2027-02-01T10:00:05Z",
        "findings": [],
    }
    with respx.mock(base_url="https://lenz.io/api/v1") as mock:
        post_route = mock.post("/check").respond(200, json=completed_body)
        get_route = mock.get("/checks/chk_123").respond(200, json=completed_body)
        cancel_route = mock.post("/checks/chk_123/cancel").respond(200, json=cancelled_body)

        with any_client.make(api_key="lenz_" + "a" * 32) as client:
            res = client.check(
                items=["The EU AI Act took effect in March 2024."],
                verifier="fact",
                suggest_edits=True,
                context="EU Regulation 2024/1689",
                exclude_sources=["acme.com"],
            )
            assert isinstance(res, Check)
            assert res.check_id == "chk_123"
            assert res.status == "completed"
            assert len(res.findings) == 1
            assert res.findings[0].verdict == "Contradicted"

            sent = json.loads(post_route.calls.last.request.content)
            assert sent == {
                "verifier": "fact",
                "suggest_edits": True,
                "context": "EU Regulation 2024/1689",
                "exclude_sources": ["acme.com"],
                "items": [{"statement": "The EU AI Act took effect in March 2024."}],
            }

            fetched = client.get_check("chk_123")
            assert fetched.check_id == "chk_123"
            assert get_route.called

            cancelled = client.cancel_check("chk_123")
            assert cancelled.status == "cancelled"
            assert cancel_route.called


def test_check_and_wait_sync_and_polling(any_client, monkeypatch: pytest.MonkeyPatch) -> None:
    import lenz_io.async_client as async_mod
    import lenz_io.client as sync_mod

    monkeypatch.setattr(sync_mod.time, "sleep", lambda _s: None)

    async def _fast_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(async_mod, "_sleep", _fast_sleep)

    queued_body = {
        "check_id": "chk_deep",
        "verifier": "fact",
        "status": "queued",
        "result": None,
        "created_at": "2027-02-01T10:00:00Z",
        "poll_after_seconds": 5,
        "credits": {"charged": 0},
        "findings": [],
    }
    running_body = {**queued_body, "status": "running"}
    done_body = {
        **queued_body,
        "status": "completed",
        "result": "issues_found",
        "completed_at": "2027-02-01T10:01:30Z",
        "poll_after_seconds": None,
        "credits": {"charged": 1},
        "findings": [_sample_fact_finding_dict()],
    }

    updates: list[str] = []
    with respx.mock(base_url="https://lenz.io/api/v1") as mock:
        mock.post("/check").respond(202, json=queued_body)
        mock.get("/checks/chk_deep").mock(
            side_effect=[
                respx.MockResponse(200, json=running_body),
                respx.MockResponse(200, json=done_body),
            ]
        )
        with any_client.make(api_key="lenz_" + "a" * 32) as client:
            final = client.check_and_wait(
                items=[ExtractedStatement(statement="The EU AI Act took effect in March 2024.")],
                verifier="fact",
                on_update=lambda c: updates.append(c.status),
            )

    assert final.status == "completed"
    assert final.result == "issues_found"
    assert len(final.findings) == 1
    assert updates == ["running", "completed"]


def test_check_and_wait_raises_check_failed_on_failure(any_client) -> None:
    failed_body = {
        "check_id": "chk_fail",
        "verifier": "fact",
        "status": "failed",
        "result": "unchecked",
        "created_at": "2027-02-01T10:00:00Z",
        "completed_at": "2027-02-01T10:00:05Z",
        "credits": {"charged": 0},
        "findings": [],
        "failure": {
            "code": "upstream_unavailable",
            "detail": "Model providers are temporarily unavailable.",
            "failure_class": "upstream_unavailable",
            "retryable": True,
            "hint": "Retry the same request shortly.",
        },
    }
    with respx.mock(base_url="https://lenz.io/api/v1") as mock:
        mock.post("/check").respond(200, json=failed_body)
        with any_client.make(api_key="lenz_" + "a" * 32) as client:
            with pytest.raises(CheckFailed) as exc_info:
                client.check_and_wait("Statement that failed.")
    assert exc_info.value.check_id == "chk_fail"
    assert exc_info.value.retryable is True
    assert exc_info.value.check is not None
    assert exc_info.value.check.status == "failed"


def test_check_input_validation_and_removed_verifiers() -> None:
    client = Lenz(api_key="lenz_" + "a" * 32)
    with pytest.raises(LenzUsageError) as exc1:
        client.check()
    assert exc1.value.code == "blank_input"

    with pytest.raises(LenzUsageError) as exc2:
        client.check(items=[])
    assert exc2.value.code == "empty_list"

    with pytest.raises(LenzUsageError) as exc3:
        client.check("stmt", items=["other"])
    assert exc3.value.code == "conflicting_input"

    for bad_v in ("math", "logic", "visual", "reference", "bogus"):
        with pytest.raises(LenzUsageError) as exc_v:
            client.check("stmt", verifier=bad_v)  # type: ignore[arg-type]
        assert exc_v.value.code == "invalid_argument"
        assert exc_v.value.param == "verifier"

    with pytest.raises(LenzUsageError) as exc4:
        client.check("stmt", exclude_sources="acme.com")  # type: ignore[arg-type]
    assert exc4.value.param == "exclude_sources"

    with pytest.raises(LenzUsageError) as exc5:
        client.check("stmt", exclude_sources=["acme.com", 42])  # type: ignore[list-item]
    assert exc5.value.param == "exclude_sources[1]"

    with pytest.raises(LenzUsageError) as exc6:
        client.check("stmt", exclude_sources=[f"s{i}.example.com" for i in range(21)])
    assert exc6.value.param == "exclude_sources"

    with pytest.raises(LenzUsageError) as exc_ridx:
        client.check(items=[{"statement": "stmt", "review_index": 2}])  # type: ignore[list-item]
    assert exc_ridx.value.param == "items[0].review_index"

    with pytest.raises(LenzUsageError) as exc_cit:
        client.check(items=[{"statement": "stmt", "citation": "10.1038/x"}], verifier="citation")  # type: ignore[list-item]
    assert exc_cit.value.param == "items[0].citation"

    for bad_key in ("suggest_rewrite", "review_id", "max_citations", "escalate", "depth", "unknown_field"):
        with pytest.raises(LenzUsageError) as exc_bk:
            client.check(items=[{"statement": "stmt", bad_key: "x"}])  # type: ignore[list-item]
        assert exc_bk.value.code == "invalid_argument"
        assert exc_bk.value.param == f"items[0].{bad_key}"

    with pytest.raises(LenzUsageError) as exc_21:
        client.check(items=[f"Statement {i}." for i in range(21)])
    assert exc_21.value.code == "invalid_argument"
    assert exc_21.value.param == "items"


def test_check_accepts_standalone_findings_and_unchecked_items(any_client) -> None:
    completed_body = {
        "check_id": "chk_from_finding",
        "verifier": "fact",
        "status": "completed",
        "result": "issues_found",
        "credits": {"charged": 1},
        "findings": [_sample_fact_finding_dict()],
    }
    standalone_fact = Finding(
        index=0,
        verifier="fact",
        statement="Standalone statement.",
        positions=[Position(start=0, end=21, text="Standalone statement.")],
    )
    standalone_cit_doi = Finding(
        index=0,
        verifier="citation",
        statement="DOI cited statement.",
        citation=CitationFindingDetail(
            cited=CitationCited(
                doi="10.1038/nature12373",
                url="https://doi.org/10.1038/nature12373",
                quotes=["quoted excerpt"],
            )
        ),
    )
    standalone_cit_url = Finding(
        index=1,
        verifier="citation",
        statement="URL cited statement.",
        citation=CitationFindingDetail(cited=CitationCited(url="https://example.org/paper")),
    )
    standalone_cit_ref = Finding(
        index=2,
        verifier="citation",
        statement="Ref-only cited statement.",
        citation=CitationFindingDetail(cited=CitationCited(reference="42 U.S.C. § 1983")),
    )
    unchecked_cit = UncheckedItem(
        item_id="itm_u_1",
        verifier="citation",
        statement="Unchecked cited sentence.",
        citation="10.1038/nature12373",
    )

    with respx.mock(base_url="https://lenz.io/api/v1") as mock:
        post_route = mock.post("/check").respond(200, json=completed_body)
        with any_client.make(api_key="lenz_" + "a" * 32) as client:
            client.check(items=[standalone_fact], verifier="fact")
            assert json.loads(post_route.calls.last.request.content) == {
                "verifier": "fact",
                "items": [
                    {
                        "statement": "Standalone statement.",
                        "positions": [{"start": 0, "end": 21, "text": "Standalone statement."}],
                    }
                ],
            }

            client.check(
                items=[standalone_cit_doi, standalone_cit_url, standalone_cit_ref, unchecked_cit],
                verifier="citation",
            )
            assert json.loads(post_route.calls.last.request.content) == {
                "verifier": "citation",
                "items": [
                    {"statement": "DOI cited statement.", "doi": "10.1038/nature12373", "quotes": ["quoted excerpt"]},
                    {"statement": "URL cited statement.", "url": "https://example.org/paper"},
                    {"statement": "Ref-only cited statement.", "cite": "42 U.S.C. § 1983"},
                    {"statement": "Unchecked cited sentence.", "cite": "10.1038/nature12373"},
                ],
            }

            for ro_v in ("math", "logic", "visual", "reference"):
                with pytest.raises(LenzUsageError) as exc_ro:
                    client.check(items=[Finding(index=0, verifier=ro_v, statement="x")])
                assert exc_ro.value.code == "invalid_argument"
                with pytest.raises(LenzUsageError) as exc_rou:
                    client.check(items=[UncheckedItem(verifier=ro_v, statement="x")])
                assert exc_rou.value.code == "invalid_argument"


@pytest.mark.parametrize("event_name", ["check.completed", "check.failed", "check.cancelled"])
def test_check_webhooks_parse_and_verify(event_name: str) -> None:
    status = event_name.split(".")[1]
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    payload = {
        "event": event_name,
        "event_id": f"evt_{status}",
        "check_id": "chk_wh_1",
        "status": status,
        "attempt": 1,
        "delivered_at": now_iso,
        "check": {
            "check_id": "chk_wh_1",
            "verifier": "fact",
            "status": status,
            "result": "issues_found" if status == "completed" else None,
            "created_at": now_iso,
            "completed_at": now_iso,
            "language": "en",
            "credits": {"charged": 1 if status == "completed" else 0},
            "findings": [_sample_fact_finding_dict()] if status == "completed" else [],
            "failure": None,
        },
    }
    raw_bytes = json.dumps(payload).encode("utf-8")
    secret = "whsec_test_secret_123"
    parsed = LenzWebhooks(secret=secret).parse(raw_bytes, {SIGNATURE_HEADER: _sign(raw_bytes, secret)})
    assert isinstance(parsed, CheckWebhookPayload)
    assert parsed.event == event_name
    assert parsed.check_id == "chk_wh_1"
    assert parsed.check is not None
    if status == "completed":
        assert parsed.check.findings[0].verdict == "Contradicted"

    parsed_direct = parse_webhook(payload)
    assert isinstance(parsed_direct, CheckWebhookPayload)


def test_run_progress_stats_triage_and_warnings() -> None:
    for name in ("RunProgress", "Stats", "RunWarning", "RunStatus"):
        assert name in lenz_io.__all__
        assert name in models.__all__
    assert get_args(RunStatus) == ("queued", "running", "completed", "failed", "cancelled")

    full = ReviewFull.model_validate(
        {
            "review_id": "rev_psw_1",
            "status": "running",
            "progress": {"message": "Checking 4 statements…", "completed": 2, "total": 4},
            "stats": {
                "triage": {"fix": 1, "review": 1, "ok": 0, "not_checked": 0},
                "completed": 2,
                "failed": 0,
                "unchecked": 5,
                "sources": 14,
                "domains": 6,
            },
            "warnings": [
                {"code": "input_truncated", "verifier": None, "message": "Draft truncated."},
                {"code": "citations_skipped", "verifier": "citation", "message": "Citations skipped."},
            ],
            "findings": [_sample_fact_finding_dict()],
        }
    )
    assert isinstance(full.progress, RunProgress)
    assert full.progress.completed == 2 and full.progress.total == 4
    assert isinstance(full.stats, Stats)
    assert full.stats.completed == 2 and full.stats.sources == 14 and full.stats.domains == 6
    assert full.stats.triage is not None
    assert full.stats.triage.model_dump() == {"fix": 1, "review": 1, "ok": 0, "not_checked": 0}
    assert len(full.warnings) == 2 and isinstance(full.warnings[0], RunWarning)

    rev_list = ReviewList.model_validate(
        {
            "items": [
                {
                    "review_id": "rev_list_1",
                    "status": "completed",
                    "result": "clean",
                    "stats": {"completed": 3, "failed": 0, "unchecked": 0, "sources": 7, "domains": 4},
                }
            ],
            "total": 1,
            "page": 1,
            "page_size": 20,
        }
    )
    assert isinstance(rev_list.items[0], ReviewListItem)
    assert rev_list.items[0].stats is not None and rev_list.items[0].stats.sources == 7


def test_finding_triage_and_verdict_mapping() -> None:
    for verdict, expected_triage in VERDICT_TO_TRIAGE.items():
        f = Finding.model_validate({"index": 0, "verifier": "fact", "status": "completed", "verdict": verdict})
        assert f.effective_triage == expected_triage
        assert f.flagged is (expected_triage in ("fix", "review"))

    f_explicit = Finding.model_validate(
        {
            "index": 1,
            "verifier": "citation",
            "status": "completed",
            "verdict": "Insufficient evidence",
            "triage": "review",
        }
    )
    t_val: FindingTriage = "review"
    r_val: RunResult = "needs_review"
    assert f_explicit.triage == t_val
    assert f_explicit.effective_triage == "review"
    assert f_explicit.flagged is True
    assert ReviewFull.model_validate({"review_id": "r", "status": "completed", "result": r_val}).result == r_val


@respx.mock
def test_get_review_triage_query_param_and_validation() -> None:
    route = respx.get("https://api.lenz.test/api/v1/reviews/rev_t1").mock(
        return_value=respx.MockResponse(
            200,
            json={
                "review_id": "rev_t1",
                "status": "completed",
                "result": "issues_found",
                "findings": [{**_sample_fact_finding_dict(), "triage": "fix"}],
            },
        )
    )
    with Lenz(api_key="lenz_test", base_url="https://api.lenz.test/api/v1") as client:
        rev = client.get_review("rev_t1", triage=["fix", "review"])
        assert isinstance(rev, ReviewFull)
        assert route.calls[0].request.url.params.get_list("triage") == ["fix", "review"]

        client.get_review("rev_t1", triage=[])
        assert list(route.calls[1].request.url.params.multi_items()) == []

        with pytest.raises(LenzUsageError) as exc_bad:
            client.get_review("rev_t1", triage=["invalid"])  # type: ignore[list-item]
        assert exc_bad.value.param == "triage"

        with pytest.raises(LenzUsageError) as exc_str:
            client.get_review("rev_t1", triage="fix")  # type: ignore[arg-type]
        assert exc_str.value.param == "triage"


@respx.mock
@pytest.mark.asyncio
async def test_async_get_review_triage_query_param() -> None:
    route = respx.get("https://api.lenz.test/api/v1/reviews/rev_t2").mock(
        return_value=respx.MockResponse(
            200,
            json={
                "review_id": "rev_t2",
                "status": "completed",
                "result": "needs_review",
                "findings": [
                    {**_sample_citation_finding_dict(), "verdict": "Insufficient evidence", "triage": "review"}
                ],
            },
        )
    )
    async with AsyncLenz(api_key="lenz_test", base_url="https://api.lenz.test/api/v1") as client:
        rev = await client.get_review("rev_t2", triage=["review"])
        assert isinstance(rev, ReviewFull)
        assert rev.result == "needs_review"
        assert route.calls[0].request.url.params.get_list("triage") == ["review"]

        with pytest.raises(LenzUsageError) as exc_bad:
            await client.get_review("rev_t2", triage=["bad"])  # type: ignore[list-item]
        assert exc_bad.value.param == "triage"


def test_cli_review_summary_uses_result_and_stats_triage() -> None:
    from lenz_io.cli.review import _summary_line, exit_code_for_review

    rev = ReviewFull.model_validate(
        {
            "review_id": "rev_cli_1",
            "status": "completed",
            "result": "needs_review",
            "stats": {
                "triage": {"fix": 0, "review": 2, "ok": 1, "not_checked": 0},
                "completed": 3,
                "failed": 0,
                "unchecked": 0,
            },
            "credits": {"charged": 3},
        }
    )
    assert exit_code_for_review(rev) == 1
    line = _summary_line(rev)
    assert "needs review" in line
    assert "3 completed" in line
    assert "2 closer look" in line

    zero_triage = ReviewFull.model_validate(
        {
            "review_id": "rev_cli_zero",
            "status": "completed",
            "result": "unchecked",
            "stats": {
                "triage": {"fix": 0, "review": 0, "ok": 0, "not_checked": 0},
                "completed": 0,
                "failed": 0,
                "unchecked": 0,
            },
            "credits": {"charged": 0},
        }
    )
    assert "no statements checked" in _summary_line(zero_triage)


@pytest.mark.parametrize(
    "retired",
    [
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
    ],
)
def test_finding_rejects_retired_verdicts(retired: str) -> None:
    with pytest.raises(ValidationError, match="Retired verdict"):
        Finding.model_validate({"index": 0, "verifier": "fact", "status": "completed", "verdict": retired})


def test_finding_enforces_verdict_triage_consistency_and_strips_retired_extras() -> None:
    with pytest.raises(ValidationError, match="Inconsistent triage"):
        Finding.model_validate(
            {"index": 0, "verifier": "fact", "status": "completed", "verdict": "Supported", "triage": "fix"}
        )

    with pytest.raises(ValidationError, match="Inconsistent triage"):
        Finding.model_validate(
            {
                "index": 0,
                "verifier": "fact",
                "status": "completed",
                "verdict": "Insufficient evidence",
                "triage": "ok",
            }
        )

    # Retired extra fields are stripped from model_dump() while .raw retains them verbatim.
    raw_finding = {
        "index": 0,
        "verifier": "fact",
        "status": "completed",
        "verdict": "Supported",
        "triage": "ok",
        "is_issue": False,
        "review_index": 3,
        "future_field": "kept",
    }
    f = Finding.model_validate(raw_finding)
    dumped_f = f.model_dump()
    assert "is_issue" not in dumped_f and "review_index" not in dumped_f
    assert dumped_f["future_field"] == "kept"
    assert f.raw == raw_finding

    raw_review = {
        "review_id": "rev_x",
        "status": "completed",
        "result": "clean",
        "outcome": "clean",
        "view": "full",
        "claims": [],
        "citations": [],
        "future_rev": 1,
    }
    rev = ReviewFull.model_validate(raw_review)
    dumped_r = rev.model_dump()
    for retired_key in ("outcome", "view", "claims", "citations"):
        assert retired_key not in dumped_r
    assert dumped_r["future_rev"] == 1
    assert rev.raw == raw_review


def test_removed_legacy_kwargs_rejected_on_both_clients(any_client, tmp_path) -> None:
    pdf = tmp_path / "draft.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    with any_client.make(api_key="lenz_" + "a" * 32) as client:
        for kw in (
            {"escalate": {}},
            {"depth": "low"},
            {"max_assessments": 5},
            {"max_verifications": 2},
            {"max_citations": 5},
            {"verdicts": ["False"]},
            {"confidence": ["low"]},
        ):
            with pytest.raises(TypeError):
                client.review("Draft.", **kw)
            with pytest.raises(TypeError):
                client.review_file(pdf, **kw)

        for kw in ({"review_id": "rev_1"}, {"suggest_rewrite": True}, {"allow_without_supplied": True}):
            with pytest.raises(TypeError):
                client.check("Stmt.", **kw)

        with pytest.raises(TypeError):
            client.get_review("rev_1", view="issues")
