"""Unit tests for unified findings, extracted statements, /check endpoints, and check.* webhooks."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
import respx

from lenz_io import (
    AccuracyVerdict,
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
    CitationVerdict,
    Coverage,
    ExtractedClaims,
    ExtractedStatement,
    ExtractOut,
    ExtractResult,
    FactFindingDetail,
    Failure,
    Finding,
    FindingStatus,
    FindingVerdict,
    Lenz,
    LenzUsageError,
    LenzWebhooks,
    ReviewFinding,
    ReviewFull,
    ReviewIssues,
    ReviewMetadataDifference,
    ReviewRegistered,
    SuggestedEditItem,
    Suggestion,
    VerifierKind,
    parse_webhook,
)
from lenz_io.webhooks import SIGNATURE_HEADER, _sign


def _sample_fact_finding_dict() -> dict:
    return {
        "index": 0,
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
        "verifier": "citation",
        "status": "completed",
        "is_issue": True,
        "statement": "Diamond sensors measure temperature in a living cell.",
        "positions": [{"start": 41, "end": 94, "text": None}],
        "verdict": "Contradicted",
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
            "reason": "metadata",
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


def test_exported_aliases_and_models() -> None:
    assert ReviewFinding is Finding
    assert ExtractResult is ExtractedClaims
    assert ExtractOut is ExtractedClaims
    assert CheckResult is Check
    assert CheckEvent is CheckWebhookPayload
    assert CheckFailedError is CheckFailed
    assert CheckTimeoutError is CheckTimeout
    assert VerifierKind is not None
    assert FindingStatus is not None
    assert AccuracyVerdict is not None
    assert CitationVerdict is not None
    assert FindingVerdict is not None
    assert ReviewRegistered is not None
    assert ReviewMetadataDifference is not None
    assert Failure is not None


def test_review_findings_models_parse_fact_and_citation_details() -> None:
    payload = {
        "review_id": "rev_abc123",
        "view": "full",
        "status": "completed",
        "outcome": "issues_found",
        "created_at": "2026-10-12T10:00:00Z",
        "completed_at": "2026-10-12T10:02:00Z",
        "language": "en",
        "poll_after_seconds": None,
        "policy": {},
        "summary": {},
        "credits": {"charged": 12},
        "findings": [_sample_fact_finding_dict(), _sample_citation_finding_dict()],
        "issues": [],
        "failures": [],
        "citation_issues": [],
        "citation_failures": [],
        "claims": [],
        "citations": [],
        "failure": None,
    }
    full = ReviewFull.model_validate(payload)
    assert len(full.findings) == 2

    f0 = full.findings[0]
    assert isinstance(f0, Finding)
    assert f0.verifier == "fact"
    assert f0.status == "completed"
    assert f0.is_issue is True
    assert f0.verdict == "Inaccurate"
    assert isinstance(f0.suggestion, Suggestion)
    assert f0.suggestion.rewrite == "The EU AI Act entered into force on 1 August 2024."
    assert len(f0.suggestion.edits) == 1
    assert isinstance(f0.suggestion.edits[0], SuggestedEditItem)
    assert f0.suggestion.edits[0].replacement == "entered into force on 1 August 2024"
    assert isinstance(f0.fact, FactFindingDetail)
    assert set(FactFindingDetail.model_fields.keys()) == {"sources", "url", "coverage"}
    # The sample payload carries no ``coverage`` key: absent parses as None.
    assert f0.fact.coverage is None
    assert f0.fact.url == "https://lenz.io/workbench/v_12345678"
    assert len(f0.fact.sources) == 1
    assert f0.fact.sources[0].source_name == "EUR-Lex"
    assert Finding().status == "completed"

    f1 = full.findings[1]
    assert f1.verifier == "citation"
    assert f1.verdict == "Contradicted"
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

    issues_payload = {**payload, "view": "issues"}
    issues_payload_clean = {k: v for k, v in issues_payload.items() if k not in ("claims", "citations")}
    issues_view = ReviewIssues.model_validate(issues_payload_clean)
    assert len(issues_view.findings) == 2
    assert issues_view.findings[0].verdict == "Inaccurate"


def test_fact_finding_coverage_present_null_and_absent() -> None:
    """``fact.coverage`` is owner-only: a full block, ``null``, or no key at all."""
    covered = _sample_fact_finding_dict()
    covered["fact"] = {
        **covered["fact"],
        "coverage": {
            "status": "covered",
            "reasons": [],
            "certificate_id": "cert_abc123",
            "certificate_url": "https://lenz.io/certificates/cert_abc123",
            "as_of": "2026-12-05T10:00:00Z",
            "currency": "EUR",
            "cap": 10000,
            "aggregate": 500000,
            "terms_version": "v5",
        },
    }
    f = Finding.model_validate(covered)
    assert f.fact is not None
    assert isinstance(f.fact.coverage, Coverage)
    assert f.fact.coverage.status == "covered"
    assert f.fact.coverage.reasons == []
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
    fn = Finding.model_validate(null_cov)
    assert fn.fact is not None
    assert fn.fact.coverage is None

    absent = _sample_fact_finding_dict()
    assert "coverage" not in absent["fact"]
    fa = Finding.model_validate(absent)
    assert fa.fact is not None
    assert fa.fact.coverage is None


def test_check_response_carries_fact_coverage(any_client) -> None:
    """A completed ``POST /check`` fact finding surfaces ``fact.coverage`` typed."""
    finding = _sample_fact_finding_dict()
    finding["fact"] = {
        **finding["fact"],
        "coverage": {"status": "covered", "reasons": [], "certificate_id": "cert_1"},
    }
    body = {
        "check_id": "chk_cov",
        "verifier": "fact",
        "status": "completed",
        "created_at": "2026-12-05T10:00:00Z",
        "completed_at": "2026-12-05T10:00:05Z",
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
    """``GET /reviews/{id}`` and ``review.completed`` webhooks surface ``fact.coverage``."""
    from lenz_io import ReviewEvent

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
        "view": "full",
        "status": "completed",
        "outcome": "issues_found",
        "created_at": "2026-12-05T10:00:00Z",
        "completed_at": "2026-12-05T10:01:00Z",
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
    webhooks = LenzWebhooks(secret=secret)
    event = webhooks.parse(wh_payload, headers={SIGNATURE_HEADER: _sign(wh_payload, secret)})
    assert isinstance(event, ReviewEvent)
    assert event.review is not None
    assert event.review.findings[0].fact is not None
    assert event.review.findings[0].fact.coverage is not None
    assert event.review.findings[0].fact.coverage.certificate_id == "cert_rev_1"


def test_extract_statements_and_backwards_compatible_claims(any_client) -> None:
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
        "claims": [
            {
                "claim": "Alpha rose 5% in 2024.",
                "positions": [{"start": 0, "end": 22, "text": "Alpha rose 5% in 2024."}],
            },
            {
                "claim": "Beta launched in Berlin.",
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
    assert [c.claim for c in out.claims] == ["Alpha rose 5% in 2024.", "Beta launched in Berlin."]


def test_extract_statements_only_payload_synthesizes_claims() -> None:
    out = ExtractResult.model_validate(
        {
            "status": "ready",
            "statements": [{"statement": "Only statements key present.", "positions": None}],
        }
    )
    assert [s.statement for s in out.statements] == ["Only statements key present."]
    assert [c.claim for c in out.claims] == ["Only statements key present."]
    assert out.claim == "Only statements key present."


@pytest.mark.parametrize("value", [0, 45, 100])
def test_review_sends_max_checks_and_boundary_values(any_client, value: int) -> None:
    with respx.mock(base_url="https://lenz.io/api/v1") as mock:
        route = mock.post("/review").respond(202, json={"review_id": "rev_1", "status": "queued"})
        with any_client.make(api_key="lenz_" + "a" * 32) as client:
            started = client.review("Draft text.", max_checks=value, max_citations=8, suggest_edits=True)
    assert started.review_id == "rev_1"
    sent = json.loads(route.calls.last.request.content)
    assert sent["max_checks"] == value
    assert sent["escalate"]["max_citations"] == 8
    assert sent["escalate"]["suggest_edits"] is True


@pytest.mark.parametrize("value", [0, 75, 100])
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
        "view": "full",
        "status": "completed",
        "outcome": "clean",
        "created_at": "2026-10-12T10:00:00Z",
        "completed_at": "2026-10-12T10:01:00Z",
        "language": "en",
        "poll_after_seconds": None,
        "policy": {"max_checks": 0},
        "summary": {},
        "credits": {"charged": 0},
        "findings": [],
        "issues": [],
        "failures": [],
        "citation_issues": [],
        "citation_failures": [],
        "claims": [],
        "citations": [],
        "failure": None,
    }
    with respx.mock(base_url="https://lenz.io/api/v1") as mock:
        post_review = mock.post("/review").respond(202, json={"review_id": "rev_wait_1", "status": "queued"})
        post_file = mock.post("/review/file").respond(202, json={"review_id": "rev_wait_1", "status": "queued"})
        mock.get("/reviews/rev_wait_1").respond(200, json=done_body)
        with any_client.make(api_key="lenz_" + "a" * 32) as client:
            res = client.review_and_wait("Draft text.", max_checks=0)
            assert res.review_id == "rev_wait_1"
            assert json.loads(post_review.calls.last.request.content)["max_checks"] == 0

            res_file = client.review_file_and_wait(b"%PDF-1.4 fake", filename="draft.pdf", max_checks=100)
            assert res_file.review_id == "rev_wait_1"
            assert b'name="max_checks"\r\n\r\n100' in post_file.calls.last.request.content


@pytest.mark.parametrize("bad_value", [-1, 101, True])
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
        "outcome": "issues_found",
        "created_at": "2026-10-12T10:00:00Z",
        "completed_at": "2026-10-12T10:00:12Z",
        "language": "en",
        "poll_after_seconds": None,
        "credits": {"charged": 1},
        "findings": [_sample_fact_finding_dict()],
        "failure": None,
    }
    cancelled_body = {
        **completed_body,
        "status": "cancelled",
        "outcome": None,
        "completed_at": "2026-10-12T10:00:05Z",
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
                suggest_rewrite=True,
                context="EU Regulation 2024/1689",
                exclude_sources=["acme.com"],
            )
            assert isinstance(res, Check)
            assert res.check_id == "chk_123"
            assert res.status == "completed"
            assert len(res.findings) == 1
            assert res.findings[0].verdict == "Inaccurate"

            sent = json.loads(post_route.calls.last.request.content)
            assert sent == {
                "verifier": "fact",
                "suggest_rewrite": True,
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
        "outcome": None,
        "created_at": "2026-10-12T10:00:00Z",
        "completed_at": None,
        "language": "en",
        "poll_after_seconds": 5,
        "credits": {"charged": 0},
        "findings": [
            {
                "index": 0,
                "verifier": "fact",
                "status": "pending",
                "is_issue": False,
                "statement": "The EU AI Act took effect in March 2024.",
            }
        ],
        "failure": None,
    }
    running_body = {**queued_body, "status": "running"}
    done_body = {
        **queued_body,
        "status": "completed",
        "outcome": "issues_found",
        "completed_at": "2026-10-12T10:01:30Z",
        "poll_after_seconds": None,
        "credits": {"charged": 10},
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
                statements=[ExtractedStatement(statement="The EU AI Act took effect in March 2024.")],
                verifier="fact",
                on_update=lambda c: updates.append(c.status),
            )

    assert final.status == "completed"
    assert final.outcome == "issues_found"
    assert len(final.findings) == 1
    assert updates == ["running", "completed"]


def test_check_and_wait_raises_check_failed_on_failure(any_client) -> None:
    failed_body = {
        "check_id": "chk_fail",
        "verifier": "fact",
        "status": "failed",
        "outcome": "unchecked",
        "created_at": "2026-10-12T10:00:00Z",
        "completed_at": "2026-10-12T10:00:05Z",
        "language": "en",
        "poll_after_seconds": None,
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


def test_check_input_validation() -> None:
    client = Lenz(api_key="lenz_" + "a" * 32)
    with pytest.raises(LenzUsageError) as exc_info:
        client.check()
    assert exc_info.value.code == "blank_input"

    with pytest.raises(LenzUsageError) as exc_info2:
        client.check(items=[])
    assert exc_info2.value.code == "empty_list"

    with pytest.raises(LenzUsageError) as exc_info3:
        client.check("stmt", items=["other"])
    assert exc_info3.value.code == "conflicting_input"

    with pytest.raises(LenzUsageError) as exc_info4:
        client.check("stmt", exclude_sources="acme.com")  # type: ignore[arg-type]
    assert exc_info4.value.code == "invalid_argument"
    assert exc_info4.value.param == "exclude_sources"


def test_check_with_review_id_and_review_index(any_client) -> None:
    completed_body = {
        "check_id": "chk_rev_1",
        "verifier": "fact",
        "status": "completed",
        "outcome": "issues_found",
        "created_at": "2026-10-12T10:00:00Z",
        "completed_at": "2026-10-12T10:00:12Z",
        "language": "en",
        "poll_after_seconds": None,
        "credits": {"charged": 1},
        "findings": [_sample_fact_finding_dict()],
        "failure": None,
    }
    with respx.mock(base_url="https://lenz.io/api/v1") as mock:
        post_route = mock.post("/check").respond(200, json=completed_body)
        with any_client.make(api_key="lenz_" + "a" * 32) as client:
            res = client.check_and_wait(
                items=[{"statement": "The EU AI Act took effect in March 2024.", "review_index": 30}],
                verifier="fact",
                review_id="  rev_parent_1  ",
            )
            assert res.check_id == "chk_rev_1"
            sent = json.loads(post_route.calls.last.request.content)
            assert sent == {
                "verifier": "fact",
                "review_id": "rev_parent_1",
                "items": [{"statement": "The EU AI Act took effect in March 2024.", "review_index": 30}],
            }


def test_check_with_review_id_and_model_items(any_client) -> None:
    from lenz_io import MoreClaimLocation, Position

    completed_body = {
        "check_id": "chk_rev_models",
        "verifier": "fact",
        "status": "completed",
        "outcome": "issues_found",
        "created_at": "2026-10-12T10:00:00Z",
        "completed_at": "2026-10-12T10:00:12Z",
        "language": "en",
        "poll_after_seconds": None,
        "credits": {"charged": 2},
        "findings": [_sample_fact_finding_dict()],
        "failure": None,
    }
    loc = MoreClaimLocation(
        claim="The EU AI Act took effect in March 2024.",
        positions=[Position(start=0, end=40, text="The EU AI Act took effect in March 2024.")],
        index=30,
    )
    ext = ExtractedStatement(
        statement="Water boils at 100 C.",
        positions=[Position(start=41, end=62, text="Water boils at 100 C.")],
    )
    with respx.mock(base_url="https://lenz.io/api/v1") as mock:
        post_route = mock.post("/check").respond(200, json=completed_body)
        with any_client.make(api_key="lenz_" + "a" * 32) as client:
            res = client.check(items=[loc, ext], review_id="rev_parent_1")
            assert res.check_id == "chk_rev_models"
            sent = json.loads(post_route.calls.last.request.content)
            assert sent == {
                "verifier": "fact",
                "review_id": "rev_parent_1",
                "items": [
                    {"statement": "The EU AI Act took effect in March 2024.", "review_index": 30},
                    {"statement": "Water boils at 100 C."},
                ],
            }


def test_check_with_review_id_and_review_index_without_statement(any_client) -> None:
    from lenz_io.models import ReviewMoreCitation

    completed_body = {
        "check_id": "chk_cit_1",
        "verifier": "citation",
        "status": "completed",
        "outcome": "issues_found",
        "created_at": "2026-10-12T10:00:00Z",
        "completed_at": "2026-10-12T10:00:12Z",
        "language": "en",
        "poll_after_seconds": None,
        "credits": {"charged": 2},
        "findings": [_sample_citation_finding_dict()],
        "failure": None,
    }
    more_cit = ReviewMoreCitation(index=5, reference="Kucsko et al. (2015)", doi="10.1038/nature12373")
    with respx.mock(base_url="https://lenz.io/api/v1") as mock:
        post_route = mock.post("/check").respond(200, json=completed_body)
        with any_client.make(api_key="lenz_" + "a" * 32) as client:
            res_direct = client.check(
                items=[{"review_index": 2}, more_cit],
                verifier="citation",
                review_id="rev_parent_1",
            )
            assert res_direct.check_id == "chk_cit_1"

            res = client.check_and_wait(
                items=[{"review_index": 2}, more_cit],
                verifier="citation",
                review_id="rev_parent_1",
            )
            assert res.check_id == "chk_cit_1"
            sent = json.loads(post_route.calls.last.request.content)
            assert sent == {
                "verifier": "citation",
                "review_id": "rev_parent_1",
                "items": [{"review_index": 2}, {"review_index": 5}],
            }


def test_check_review_context_validation(any_client) -> None:
    with any_client.make(api_key="lenz_" + "a" * 32) as client:
        for bad_rid in ("   ", "a" * 65, 123):
            with pytest.raises(LenzUsageError) as exc:
                client.check("stmt", review_id=bad_rid)  # type: ignore[arg-type]
            assert exc.value.param == "review_id"

        for bad_ridx in (-1, True, "3", 1.0):
            with pytest.raises(LenzUsageError) as exc:
                client.check(items=[{"statement": "stmt", "review_index": bad_ridx}], review_id="rev_1")
            assert exc.value.param == "items[0].review_index"

        with pytest.raises(LenzUsageError) as exc:
            client.check(items=[{"statement": "stmt", "review_index": 2}])
        assert exc.value.param == "items[0].review_index"

        with pytest.raises(LenzUsageError) as exc:
            client.check(items=[{"statement": ""}], review_id="rev_1")
        assert exc.value.code == "blank_item"

        with pytest.raises(LenzUsageError) as exc:
            client.check(items=[{"review_index": 2, "statement": 123}], review_id="rev_1")  # type: ignore[dict-item]
        assert exc.value.param == "items[0].statement"

        with pytest.raises(LenzUsageError) as exc:
            client.check("stmt", review_id="rev_1", context="ctx")
        assert exc.value.code == "conflicting_input"

        with pytest.raises(LenzUsageError) as exc:
            client.check("stmt", review_id="rev_1", exclude_sources=["acme.com"])
        assert exc.value.code == "conflicting_input"

        with pytest.raises(LenzUsageError) as exc:
            client.check("stmt", review_id="rev_1", supplied_sources=[{"text": "doc"}])
        assert exc.value.code == "conflicting_input"

        with pytest.raises(LenzUsageError) as exc:
            client.check(statements=[{"statement": "stmt", "context": "ctx"}], review_id="rev_1")
        assert exc.value.code == "conflicting_input"
        assert exc.value.param == "statements[0].context"

        with pytest.raises(LenzUsageError) as exc:
            client.check(
                statements=[{"statement": "stmt", "positions": [{"start": 0, "end": 4, "text": "stmt"}]}],
                review_id="rev_1",
            )
        assert exc.value.code == "conflicting_input"
        assert exc.value.param == "statements[0].positions"


def test_more_claim_location_parses_index() -> None:
    import lenz_io
    from lenz_io import CheckItemInput, ClaimLocation, MoreClaimLocation

    assert MoreClaimLocation is ClaimLocation
    assert "CheckItemInput" in lenz_io.__all__
    assert "MoreClaimLocation" in lenz_io.__all__
    assert "review_index" in CheckItemInput.__annotations__
    loc = MoreClaimLocation.model_validate(
        {"claim": "Extra statement.", "positions": [{"start": 10, "end": 26, "text": "Extra statement."}], "index": 31}
    )
    assert loc.index == 31
    assert loc.claim == "Extra statement."
    assert MoreClaimLocation.model_validate({"claim": "Legacy."}).index is None


def test_review_unchecked_items_and_check_passthrough(any_client) -> None:
    import lenz_io
    from lenz_io import UncheckedItem

    assert "UncheckedItem" in lenz_io.__all__
    payload = {
        "review_id": "rev_unc_1",
        "view": "full",
        "status": "completed",
        "outcome": "clean",
        "created_at": "2026-10-12T10:00:00Z",
        "completed_at": "2026-10-12T10:01:00Z",
        "language": "en",
        "poll_after_seconds": None,
        "policy": {},
        "summary": {},
        "credits": {"charged": 30},
        "findings": [],
        "unchecked": [
            {
                "verifier": "fact",
                "index": 30,
                "statement": "Unchecked fact statement.",
                "citation": None,
                "positions": [{"start": 100, "end": 125}],
            },
            {
                "verifier": "citation",
                "index": 4,
                "statement": "Unchecked cited sentence.",
                "citation": "10.1038/nature12373",
                "positions": [{"start": 130, "end": 155}],
            },
        ],
        "issues": [],
        "failures": [],
        "citation_issues": [],
        "citation_failures": [],
        "claims": [],
        "citations": [],
        "failure": None,
    }
    full = ReviewFull.model_validate(payload)
    assert full.unchecked is not None
    assert len(full.unchecked) == 2
    assert isinstance(full.unchecked[0], UncheckedItem)
    assert full.unchecked[0].verifier == "fact"
    assert full.unchecked[0].index == 30
    assert full.unchecked[0].citation is None
    assert full.unchecked[1].verifier == "citation"
    assert full.unchecked[1].index == 4
    assert full.unchecked[1].citation == "10.1038/nature12373"

    completed_body = {
        "check_id": "chk_unc_1",
        "verifier": "citation",
        "status": "completed",
        "outcome": "issues_found",
        "created_at": "2026-10-12T10:02:00Z",
        "completed_at": "2026-10-12T10:02:10Z",
        "language": "en",
        "poll_after_seconds": None,
        "credits": {"charged": 1},
        "findings": [_sample_citation_finding_dict()],
        "failure": None,
    }
    with respx.mock(base_url="https://lenz.io/api/v1") as mock:
        post_route = mock.post("/check").respond(200, json=completed_body)
        with any_client.make(api_key="lenz_" + "a" * 32) as client:
            res = client.check(items=[full.unchecked[1]], verifier="citation", review_id="rev_unc_1")
            assert res.check_id == "chk_unc_1"
            sent = json.loads(post_route.calls.last.request.content)
            assert sent == {
                "verifier": "citation",
                "review_id": "rev_unc_1",
                "items": [
                    {
                        "statement": "Unchecked cited sentence.",
                        "review_index": 4,
                        "citation": "10.1038/nature12373",
                    }
                ],
            }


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
            "outcome": "issues_found" if status == "completed" else None,
            "created_at": now_iso,
            "completed_at": now_iso,
            "language": "en",
            "poll_after_seconds": None,
            "credits": {"charged": 10 if status == "completed" else 0},
            "findings": [_sample_fact_finding_dict()] if status == "completed" else [],
            "failure": None,
        },
    }
    raw_bytes = json.dumps(payload).encode("utf-8")
    secret = "whsec_test_secret_123"
    sig = _sign(raw_bytes, secret)

    webhooks = LenzWebhooks(secret=secret)
    parsed = webhooks.parse(raw_bytes, {SIGNATURE_HEADER: sig})
    assert isinstance(parsed, CheckWebhookPayload)
    assert parsed.event == event_name
    assert parsed.event_id == f"evt_{status}"
    assert parsed.check_id == "chk_wh_1"
    assert parsed.task_id == "chk_wh_1"
    assert parsed.status == status
    assert parsed.check is not None
    assert parsed.check.check_id == "chk_wh_1"
    if status == "completed":
        assert len(parsed.check.findings) == 1
        assert parsed.check.findings[0].verdict == "Inaccurate"

    parsed_direct = parse_webhook(payload)
    assert isinstance(parsed_direct, CheckWebhookPayload)
    assert parsed_direct.check_id == "chk_wh_1"


def test_run_progress_stats_and_warnings_models_and_exports() -> None:
    import lenz_io
    from lenz_io import Progress, ReviewList, ReviewListItem, RunProgress, RunWarning, Stats, models

    for name in ("RunProgress", "Stats", "RunWarning"):
        assert name in lenz_io.__all__
        assert name in models.__all__

    # Existing TaskStatus Progress stays distinct and untouched.
    assert Progress is not RunProgress
    legacy_p = Progress(step="research", index=2, total=4)
    assert legacy_p.step == "research"

    # Full review with progress, stats (including sources + domains), and warnings.
    full = ReviewFull.model_validate(
        {
            "review_id": "rev_psw_1",
            "view": "full",
            "status": "verifying",
            "outcome": None,
            "created_at": "2026-10-12T10:00:00Z",
            "completed_at": None,
            "language": "en",
            "poll_after_seconds": 3,
            "progress": {"message": "Checking 4 statements…", "completed": 2, "total": 4, "extra_future": True},
            "stats": {
                "checked": 2,
                "issues": 1,
                "failed": 0,
                "unchecked": 5,
                "sources": 14,
                "domains": 6,
            },
            "warnings": [
                {"code": "input_truncated", "verifier": None, "message": "Draft was truncated at 50,000 characters."},
                {
                    "code": "citations_skipped",
                    "verifier": "citation",
                    "message": "Citations on a linked URL are not checked.",
                },
            ],
            "policy": {},
            "summary": {"claims_selected": 4},
            "credits": {"charged": 4},
            "findings": [_sample_fact_finding_dict()],
            "issues": [],
            "failures": [],
            "citation_issues": [],
            "citation_failures": [],
            "claims": [],
            "citations": [],
            "failure": None,
        }
    )
    assert isinstance(full.progress, RunProgress)
    assert full.progress.message == "Checking 4 statements…"
    assert full.progress.completed == 2
    assert full.progress.total == 4
    assert isinstance(full.stats, Stats)
    assert full.stats.checked == 2
    assert full.stats.issues == 1
    assert full.stats.failed == 0
    assert full.stats.unchecked == 5
    assert full.stats.sources == 14
    assert full.stats.domains == 6
    assert full.stats.raw == {
        "checked": 2,
        "issues": 1,
        "failed": 0,
        "unchecked": 5,
        "sources": 14,
        "domains": 6,
    }
    assert len(full.warnings) == 2
    assert isinstance(full.warnings[0], RunWarning)
    assert full.warnings[0].code == "input_truncated"
    assert full.warnings[0].verifier is None
    assert full.warnings[0].raw == {
        "code": "input_truncated",
        "verifier": None,
        "message": "Draft was truncated at 50,000 characters.",
    }
    assert full.warnings[1].verifier == "citation"
    assert full.warnings[1].message == "Citations on a linked URL are not checked."

    # ReviewIssues with zero-retention stats (domains=None).
    issues = ReviewIssues.model_validate(
        {
            "review_id": "rev_psw_2",
            "view": "issues",
            "status": "completed",
            "outcome": "issues_found",
            "progress": None,
            "stats": {"checked": 4, "issues": 1, "failed": 0, "unchecked": 0, "sources": 9, "domains": None},
            "warnings": [{"code": "truncated", "message": "Truncated."}],
        }
    )
    assert issues.progress is None
    assert issues.stats is not None
    assert issues.stats.sources == 9
    assert issues.stats.domains is None
    assert len(issues.warnings) == 1
    assert issues.warnings[0].verifier is None

    # ReviewListItem / ReviewList with stats (present and omitted).
    rev_list = ReviewList.model_validate(
        {
            "items": [
                {
                    "review_id": "rev_list_1",
                    "status": "completed",
                    "outcome": "clean",
                    "stats": {"checked": 3, "issues": 0, "failed": 0, "unchecked": 0, "sources": 7, "domains": 4},
                },
                {
                    "review_id": "rev_list_legacy",
                    "status": "completed",
                    "outcome": "clean",
                },
            ],
            "total": 2,
            "page": 1,
            "page_size": 20,
        }
    )
    assert isinstance(rev_list.items[0], ReviewListItem)
    assert rev_list.items[0].stats is not None
    assert rev_list.items[0].stats.sources == 7
    assert rev_list.items[0].stats.domains == 4
    assert rev_list.items[0].stats.raw == {
        "checked": 3,
        "issues": 0,
        "failed": 0,
        "unchecked": 0,
        "sources": 7,
        "domains": 4,
    }
    assert rev_list.items[1].stats is None

    # Check in-flight and settled (plus backward compatibility when fields are omitted).
    chk_live = Check.model_validate(
        {
            "check_id": "chk_psw_1",
            "verifier": "fact",
            "status": "running",
            "progress": {"message": "Researching statement…", "completed": 1, "total": 3},
        }
    )
    assert isinstance(chk_live.progress, RunProgress)
    assert chk_live.progress.message == "Researching statement…"
    assert chk_live.progress.completed == 1
    assert chk_live.progress.total == 3
    assert chk_live.progress.raw == {"message": "Researching statement…", "completed": 1, "total": 3}
    assert chk_live.stats is None
    assert chk_live.warnings == []

    chk_done = Check.model_validate(
        {
            "check_id": "chk_psw_2",
            "verifier": "fact",
            "status": "completed",
            "outcome": "issues_found",
            "stats": {"checked": 3, "issues": 1, "failed": 0, "unchecked": 0, "sources": 11, "domains": None},
            "warnings": [{"code": "partial_sources", "verifier": "fact", "message": "One source timed out."}],
            "findings": [_sample_fact_finding_dict()],
        }
    )
    assert chk_done.progress is None
    assert chk_done.stats is not None
    assert chk_done.stats.sources == 11
    assert chk_done.stats.domains is None
    assert len(chk_done.warnings) == 1
    assert chk_done.warnings[0].code == "partial_sources"

    # Explicit nulls inside progress, stats, and warnings coerce to defaults without raising.
    null_review = ReviewFull.model_validate(
        {
            "review_id": "rev_nulls",
            "status": "verifying",
            "progress": {"message": None, "completed": None, "total": None},
            "stats": {"checked": None, "issues": None, "failed": None, "unchecked": None, "sources": None},
            "warnings": None,
        }
    )
    assert null_review.progress is not None
    assert null_review.progress.message == ""
    assert null_review.progress.completed == 0
    assert null_review.stats is not None
    assert (
        null_review.stats.checked,
        null_review.stats.issues,
        null_review.stats.failed,
        null_review.stats.unchecked,
    ) == (
        0,
        0,
        0,
        0,
    )
    assert null_review.warnings == []

    null_warning_check = Check.model_validate(
        {
            "check_id": "chk_nulls",
            "status": "completed",
            "warnings": [{"code": None, "verifier": None, "message": None}],
        }
    )
    assert len(null_warning_check.warnings) == 1
    assert null_warning_check.warnings[0].code == ""
    assert null_warning_check.warnings[0].message == ""
    assert Check.model_validate({"check_id": "chk_null_list", "status": "completed", "warnings": None}).warnings == []

    # Backward compatibility: legacy review payload without progress/stats/warnings.
    legacy_full = ReviewFull.model_validate({"review_id": "rev_old", "status": "completed", "outcome": "clean"})
    assert legacy_full.progress is None
    assert legacy_full.stats is None
    assert legacy_full.warnings == []
    assert legacy_full.summary.claims_selected is None
