"""``POST /review`` and ``GET /reviews/{review_id}``: the submit call, the two
typed views, the wait helper, the webhook event and the error codes.

Every body here is a recorded server response (``tests/fixtures/contract/
review_*.json``, shared with the Node SDK), so the models are exercised
against what the API actually sends in each state, not against a hand-made
stand-in.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from conftest import AnyClient, make_client

from lenz_io import (
    ClaimLocation,
    EscalationPolicy,
    Lenz,
    LenzError,
    LenzGoneError,
    LenzPipelineError,
    LenzRateLimitError,
    LenzTimeoutError,
    LenzUpstreamUnavailableError,
    LenzValidationError,
    LenzWebhooks,
    ReviewEvent,
    ReviewExport,
    ReviewFailed,
    ReviewFull,
    ReviewIssues,
    ReviewStarted,
    ReviewTimeout,
    VerificationCompleted,
    parse_webhook,
)

# Every test here runs on both clients (``any_client`` in conftest.py): the
# same calls and assertions against ``Lenz`` and ``AsyncLenz``.
pytestmark = pytest.mark.usefixtures("any_client")


@pytest.fixture()
def client() -> Iterator[Any]:
    with make_client(api_key="lenz_test_abc123") as c:
        yield c


@pytest.fixture()
def unauth_client() -> Iterator[Any]:
    with make_client() as c:
        yield c


BASE = "https://lenz.io/api/v1"
FIXTURES = Path(__file__).parent / "fixtures" / "contract"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture()
def no_sleep(any_client: AnyClient) -> list[float]:
    return any_client.slept


# ── submit ──────────────────────────────────────────────────────────────────


class TestSubmit:
    def test_returns_review_started_and_posts_the_text(self, client):
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            started = client.review("The EU AI Act entered into force on 1 August 2024.")
        assert isinstance(started, ReviewStarted)
        assert started.review_id == "442b6aa9"
        assert started.status == "queued"
        body = json.loads(route.calls.last.request.content)
        assert body == {"text": "The EU AI Act entered into force on 1 August 2024.", "visibility": "private"}

    def test_flat_policy_kwargs_become_the_wire_escalate_object(self, client):
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            client.review(
                "draft",
                verdicts=["False"],
                confidence=["low", "medium"],
                max_assessments=5,
                max_verifications=0,
            )
        body = json.loads(route.calls.last.request.content)
        assert body["escalate"] == {
            "verdicts": ["False"],
            "confidence": ["low", "medium"],
            "max_assessments": 5,
            "max_verifications": 0,
        }
        # Nothing of the policy leaks to the top level, where the server
        # rejects an unknown field with a 422 rather than ignoring it.
        assert "max_verifications" not in body

    def test_deprecated_depth_is_silent_noop_on_review_and_models(self, client):
        assert EscalationPolicy().depth == "standard"
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            client.review("draft", depth="low", max_verifications=2)
        body = json.loads(route.calls.last.request.content)
        assert "depth" not in body
        assert body["escalate"] == {"max_verifications": 2}

    def test_deprecated_depth_alone_omits_escalate_on_review(self, client):
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            client.review("draft", depth="low")
        body = json.loads(route.calls.last.request.content)
        assert body == {"text": "draft", "visibility": "private"}

    def test_deprecated_depth_is_silent_noop_on_review_file(self, client):
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review/file").respond(202, json=_load("review_accepted.json"))
            client.review_file(
                b"PK\x03\x04fake-docx",
                filename="draft.docx",
                depth="low",
                escalate={"depth": "low", "max_verifications": 2},
            )
        raw_body = route.calls.last.request.content.decode("utf-8", errors="replace")
        assert '"depth"' not in raw_body
        assert '"max_verifications": 2' in raw_body

    def test_deprecated_depth_only_escalate_omits_escalate_field_on_review_file(self, client):
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review/file").respond(202, json=_load("review_accepted.json"))
            client.review_file(
                b"PK\x03\x04fake-docx",
                filename="draft.docx",
                depth="low",
                escalate={"depth": "low"},
            )
        raw_body = route.calls.last.request.content.decode("utf-8", errors="replace")
        assert 'name="escalate"' not in raw_body
        assert '"depth"' not in raw_body

    def test_empty_selector_lists_are_sent_not_dropped(self, client):
        # `[]` means "no label rule", a legal policy; dropping it would bring
        # back the server default and deep-check rows the caller excluded.
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            client.review("draft", verdicts=[], confidence=[])
        assert json.loads(route.calls.last.request.content)["escalate"] == {"verdicts": [], "confidence": []}

    @pytest.mark.parametrize(
        ("webhook_url", "expected"),
        [(None, "absent"), ("", ""), ("https://example.com/hook", "https://example.com/hook")],
    )
    def test_webhook_url_has_three_states(self, client, webhook_url, expected):
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            client.review("draft", webhook_url=webhook_url)
        body = json.loads(route.calls.last.request.content)
        if expected == "absent":
            assert "webhook_url" not in body
        else:
            assert body["webhook_url"] == expected

    def test_language_and_visibility(self, client):
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            client.review("draft", language="de", visibility="unlisted")
        body = json.loads(route.calls.last.request.content)
        assert body["language"] == "de"
        assert body["visibility"] == "unlisted"

    def test_sends_an_idempotency_key_so_a_retry_cannot_start_a_second_review(self, client):
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            client.review("draft")
            client.review("draft", idempotency_key="my-key")
        first, second = route.calls[0].request, route.calls[1].request
        assert len(first.headers["Idempotency-Key"]) == 32
        assert second.headers["Idempotency-Key"] == "my-key"

    def test_retried_submit_reuses_its_key(self, client, no_sleep):
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").mock(
                side_effect=[httpx.Response(502), httpx.Response(202, json=_load("review_accepted.json"))]
            )
            client.review("draft")
        keys = {c.request.headers["Idempotency-Key"] for c in route.calls}
        assert len(route.calls) == 2 and len(keys) == 1

    def test_selectors_accept_any_iterable_but_not_a_bare_string(self, client):
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            client.review("draft", verdicts=("False",), confidence={"low"})
        assert json.loads(route.calls.last.request.content)["escalate"] == {
            "verdicts": ["False"],
            "confidence": ["low"],
        }
        with pytest.raises(ValueError):
            client.review("draft", verdicts="False")  # type: ignore[arg-type]

    def test_empty_visibility_is_omitted(self, client):
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            client.review("draft", visibility="")
        assert "visibility" not in json.loads(route.calls.last.request.content)

    def test_a_conflict_naming_the_review_returns_it(self, client, no_sleep):
        # The first attempt's socket dropped after the server took it; the
        # retry, under the same key, finds that review still being created.
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").mock(
                side_effect=[
                    httpx.ReadError("dropped"),
                    httpx.Response(
                        409,
                        json={"detail": "still being created", "code": "idempotency_conflict", "review_id": "442b6aa9"},
                    ),
                ]
            )
            started = client.review("draft")
        assert started.review_id == "442b6aa9"
        assert len({c.request.headers["Idempotency-Key"] for c in route.calls}) == 1

    def test_a_conflict_without_a_review_id_raises(self, client):
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(
                409, json={"detail": "still being created", "code": "idempotency_conflict", "review_id": None}
            )
            with pytest.raises(LenzError) as exc:
                client.review("draft")
        assert exc.value.status_code == 409

    def test_empty_text_is_refused_before_the_network(self, client):
        with pytest.raises(ValueError):
            client.review("   ")

    def test_context_is_trimmed_and_sent_or_omitted_when_none(self, client):
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            client.review("She won in 2024.", context="  Marie Curie biography excerpt.  ")
            client.review("She won in 2024.", context=None)
            client.review("See https://example.com for details.", context="Context for prose with URL")
            client.review("https://[::1", context="Context for malformed URL")
            client.review("https://user@", context="Context for userinfo-only URL")
            client.review("http://:80", context="Context for port-only URL")
        bodies = [json.loads(c.request.content) for c in route.calls]
        assert bodies[0]["context"] == "Marie Curie biography excerpt."
        assert "context" not in bodies[1]
        assert bodies[2]["context"] == "Context for prose with URL"
        assert bodies[3]["context"] == "Context for malformed URL"
        assert bodies[4]["context"] == "Context for userinfo-only URL"
        assert bodies[5]["context"] == "Context for port-only URL"

    def test_context_unicode_code_point_boundary(self, client):
        from lenz_io import LenzUsageError

        emoji_1500 = "\U0001f525" * 1500
        padded_1500 = f"  {'a' * 1500}  "
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            client.review("Draft text.", context=emoji_1500)
            client.review("Draft text.", context=padded_1500)
        assert json.loads(route.calls[0].request.content)["context"] == emoji_1500
        assert json.loads(route.calls[1].request.content)["context"] == "a" * 1500

        with respx.mock(base_url=BASE, assert_all_called=False) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            for over in ("\U0001f525" * 1501, "a" * 1501):
                with pytest.raises(LenzUsageError) as exc_info:
                    client.review("Draft text.", context=over)
                assert exc_info.value.code == "invalid_argument"
                assert exc_info.value.param == "context"
            assert route.call_count == 0

    @pytest.mark.parametrize("bad_context", ["", "   \t\n ", 123, True, ["bg"]])
    def test_context_validation_errors_before_network(self, client, bad_context):
        from lenz_io import LenzUsageError

        with respx.mock(base_url=BASE, assert_all_called=False) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            with pytest.raises(LenzUsageError) as exc_info:
                client.review("Draft text.", context=bad_context)
            assert exc_info.value.code == "invalid_argument"
            assert exc_info.value.param == "context"
            assert route.call_count == 0

    @pytest.mark.parametrize(
        "url_draft",
        [
            "https://example.com/article",
            "  http://example.com/page  ",
            "HTTPS://example.com",
            "HTTP://Example.COM/page",
        ],
    )
    def test_context_rejected_for_bare_url_before_network(self, client, url_draft):
        from lenz_io import LenzUsageError

        with respx.mock(base_url=BASE, assert_all_called=False) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            with pytest.raises(LenzUsageError) as exc_info:
                client.review(url_draft, context="Surrounding text")
            assert exc_info.value.code == "conflicting_input"
            assert exc_info.value.param == "context"
            assert route.call_count == 0

    def test_review_and_wait_forwards_context_only_when_provided(self, client, no_sleep):
        completed = _load("review_completed.json")
        with respx.mock(base_url=BASE) as r:
            post = r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get(f"/reviews/{completed['review_id']}").respond(200, json=completed)
            result = client.review_and_wait("She won in 2024.", context="  Preceding paragraph.  ")
        assert result.review_id == completed["review_id"]
        assert json.loads(post.calls.last.request.content)["context"] == "Preceding paragraph."

    @pytest.mark.sync_only
    def test_review_and_wait_omits_context_kwarg_for_legacy_subclass_overrides(self, no_sleep):
        seen_kwargs: dict[str, Any] = {}

        class LegacySubclass(Lenz):
            def review(self, text: str, **kwargs: Any) -> ReviewStarted:
                seen_kwargs.clear()
                seen_kwargs.update(kwargs)
                return ReviewStarted.model_validate(_load("review_accepted.json"))

        completed = _load("review_completed.json")
        with respx.mock(base_url=BASE) as r:
            r.get(f"/reviews/{completed['review_id']}").respond(200, json=completed)
            with LegacySubclass(api_key="lenz_test_abc123") as sub:
                sub.review_and_wait("Draft text.")
        assert "context" not in seen_kwargs

    def test_review_file_does_not_accept_context(self, client):
        import inspect

        from lenz_io import AsyncLenz

        for cls in (Lenz, AsyncLenz):
            assert "context" not in inspect.signature(cls.review_file).parameters
            assert "context" not in inspect.signature(cls.review_file_and_wait).parameters
        with pytest.raises(TypeError):
            client.review_file(b"%PDF-1.4 fake", filename="draft.pdf", context="bg")  # type: ignore[call-arg]

    def test_exclude_sources_sent_when_provided_and_omitted_when_none(self, client):
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            client.review(
                "Draft text.",
                exclude_sources=["example.com", "https://blog.example.com/post", "10.1000/xyz"],
            )
            client.review("Draft text.", exclude_sources=[])
            client.review("Draft text.", exclude_sources=None)
            client.review("Draft text.")
            client.review("https://example.com/article", exclude_sources=["mirror.example.com"])
            client.review("Draft text.", exclude_sources=[f"s{i}.example.com" for i in range(20)])
        bodies = [json.loads(c.request.content) for c in route.calls]
        assert bodies[0]["exclude_sources"] == ["example.com", "https://blog.example.com/post", "10.1000/xyz"]
        assert bodies[1]["exclude_sources"] == []
        assert "exclude_sources" not in bodies[2]
        assert "exclude_sources" not in bodies[3]
        assert bodies[4]["exclude_sources"] == ["mirror.example.com"]
        assert len(bodies[5]["exclude_sources"]) == 20

    @pytest.mark.parametrize("bad_sources", ["acme.com", b"acme.com", 123, {"a": "b"}])
    def test_exclude_sources_rejects_non_sequence_before_network(self, client, bad_sources):
        from lenz_io import LenzUsageError

        with respx.mock(base_url=BASE, assert_all_called=False) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            with pytest.raises(LenzUsageError) as exc_info:
                client.review("Draft text.", exclude_sources=bad_sources)
            assert exc_info.value.code == "invalid_argument"
            assert exc_info.value.param == "exclude_sources"
            assert route.call_count == 0

    def test_exclude_sources_rejects_non_string_element_and_over_20_before_network(self, client):
        from lenz_io import LenzUsageError

        with respx.mock(base_url=BASE, assert_all_called=False) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            with pytest.raises(LenzUsageError) as exc_item:
                client.review("Draft text.", exclude_sources=["ok.com", 42])  # type: ignore[list-item]
            assert exc_item.value.code == "invalid_argument"
            assert exc_item.value.param == "exclude_sources[1]"

            with pytest.raises(LenzUsageError) as exc_len:
                client.review("Draft text.", exclude_sources=[f"s{i}.example.com" for i in range(21)])
            assert exc_len.value.code == "invalid_argument"
            assert exc_len.value.param == "exclude_sources"
            assert route.call_count == 0

    def test_review_and_wait_forwards_exclude_sources(self, client, no_sleep):
        completed = _load("review_completed.json")
        with respx.mock(base_url=BASE) as r:
            post = r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get(f"/reviews/{completed['review_id']}").respond(200, json=completed)
            result = client.review_and_wait("Draft text.", exclude_sources=["acme.com", "10.1000/xyz"])
        assert result.review_id == completed["review_id"]
        assert json.loads(post.calls.last.request.content)["exclude_sources"] == ["acme.com", "10.1000/xyz"]

    @pytest.mark.sync_only
    def test_review_and_wait_omits_exclude_sources_kwarg_for_legacy_subclass_overrides(self, no_sleep):
        seen_kwargs: dict[str, Any] = {}

        class LegacySubclass(Lenz):
            def review(self, text: str, **kwargs: Any) -> ReviewStarted:
                seen_kwargs.clear()
                seen_kwargs.update(kwargs)
                return ReviewStarted.model_validate(_load("review_accepted.json"))

        completed = _load("review_completed.json")
        with respx.mock(base_url=BASE) as r:
            r.get(f"/reviews/{completed['review_id']}").respond(200, json=completed)
            with LegacySubclass(api_key="lenz_test_abc123") as sub:
                sub.review_and_wait("Draft text.")
        assert "exclude_sources" not in seen_kwargs


# ── errors ──────────────────────────────────────────────────────────────────


class TestErrors:
    def test_review_in_flight_raises_at_once_with_retry_after(self, client, no_sleep):
        # A 60 s wait is within the ladder's sleep cap, but a review runs for
        # minutes: sleeping it three times over inside a submit is a hidden
        # three-minute block that most likely ends in the same 429.
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(
                429, json=_load("error_review_in_flight_429.json"), headers={"Retry-After": "60"}
            )
            with pytest.raises(LenzRateLimitError) as exc:
                client.review("draft")
        assert route.call_count == 1
        assert no_sleep == []
        assert exc.value.code == "review_in_flight"
        assert exc.value.retry_after == 60

    def test_review_in_flight_retry_after_from_the_body(self, client, no_sleep):
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(429, json=_load("error_review_in_flight_429.json"))
            with pytest.raises(LenzRateLimitError) as exc:
                client.review("draft")
        assert exc.value.retry_after == 60

    @pytest.mark.parametrize("code", ["invalid_verdict_label", "invalid_confidence_band", "webhook_secret_missing"])
    def test_validation_codes_surface(self, client, code):
        body = _load("error_review_invalid_verdict_label_422.json")
        body["code"] = code
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(422, json=body)
            with pytest.raises(LenzValidationError) as exc:
                client.review("draft")
        assert exc.value.code == code
        assert exc.value.errors[0]["loc"][-1] == "verdicts"

    @pytest.mark.parametrize("code", ["capacity", "upstream_unavailable"])
    def test_503_codes_raise_upstream_unavailable(self, client, code, no_sleep):
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(503, json={"detail": "busy", "code": code, "retry_after": 90})
            with pytest.raises(LenzUpstreamUnavailableError) as exc:
                client.review("draft")
        assert exc.value.retry_after == 90

    def test_a_body_only_503_wait_in_retry_after_seconds_is_honoured(self, client, no_sleep):
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(
                503, json={"detail": "busy", "code": "capacity", "retry_after_seconds": 120}
            )
            with pytest.raises(LenzUpstreamUnavailableError) as exc:
                client.review("draft")
        # 120 s is past the ladder's sleep cap: raised at once, carrying the wait
        assert route.call_count == 1
        assert exc.value.retry_after == 120

    def test_extract_daily_limit_on_a_url_review(self, client, no_sleep):
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(
                429,
                json={
                    "detail": "Daily /extract limit reached.",
                    "code": "extract_daily_limit",
                    "reset_in_seconds": 7200,
                },
            )
            with pytest.raises(LenzRateLimitError) as exc:
                client.review("https://example.com/post")
        assert exc.value.code == "extract_daily_limit"
        assert exc.value.retry_after == 7200

    def test_purged_review_is_gone(self, client):
        with respx.mock(base_url=BASE) as r:
            r.get("/reviews/442b6aa9").respond(
                410, json={"detail": "Review removed.", "code": "purged", "purged_at": "2026-10-25T00:00:00Z"}
            )
            with pytest.raises(LenzGoneError) as exc:
                client.get_review("442b6aa9")
        assert exc.value.purged_at == "2026-10-25T00:00:00Z"


# ── read ────────────────────────────────────────────────────────────────────


class TestGetReview:
    def test_full_view_is_the_default(self, client):
        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews/442b6aa9").respond(200, json=_load("review_completed.json"))
            review = client.get_review("442b6aa9")
        assert "view" not in route.calls.last.request.url.params
        assert isinstance(review, ReviewFull)
        assert review.view == "full"
        assert review.outcome == "issues_found"
        assert review.credits.charged == 14
        assert [c.index for c in review.claims] == [0, 1, 2, 3]

    def test_issues_view(self, client):
        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews/442b6aa9").respond(200, json=_load("review_completed_issues.json"))
            review = client.get_review("442b6aa9", view="issues")
        assert route.calls.last.request.url.params["view"] == "issues"
        assert isinstance(review, ReviewIssues)
        assert not hasattr(review, "claims")
        assert review.issues[0].verdict == "False"

    def test_unknown_view_is_refused_locally(self, client):
        with pytest.raises(ValueError):
            client.get_review("442b6aa9", view="bogus")  # type: ignore[call-overload]


class TestModels:
    def test_completed_issue_fields(self):
        review = ReviewFull.model_validate(_load("review_completed.json"))
        # ordered by final verdict, then confidence band
        issue, other = review.issues
        assert issue.claim_index == 0
        assert issue.claim == "The EU AI Act entered into force in March 2024."
        assert issue.verified_claim is None
        assert (issue.verdict, issue.confidence, issue.source) == ("False", "high", "verification")
        assert issue.verification_id == "c9b769e1"
        assert issue.verification_status == "completed"
        assert issue.url.startswith("https://lenz.io/c/")
        assert issue.escalation.matched_rules == ["verdict", "confidence"]
        assert issue.escalation.disposition == "planned"
        assert issue.key_finding and issue.rationale
        assert issue.suggested_rewrite == "The EU AI Act entered into force on 1 August 2024."
        assert issue.failure is None
        # a deep check that found the claim false but established no correction
        assert (other.claim_index, other.confidence, other.suggested_rewrite) == (3, "medium", None)
        assert other.claim.startswith("About 40% of European companies")

    def test_claim_rows_carry_result_assessment_and_deep_check(self):
        review = ReviewFull.model_validate(_load("review_completed.json"))
        quick, deep = review.claims[1], review.claims[3]
        assert quick.result.source == "assessment" and quick.result.is_issue is False
        assert quick.escalation.disposition == "not_selected"
        assert quick.verification is None
        # the deep check overrode the quick verdict
        assert deep.assessment.verdict == "Mostly False"
        assert deep.result.verdict == "False" and deep.result.source == "verification"
        v = deep.verification
        assert (v.status, v.content_status, v.depth, v.visibility) == ("completed", "available", "low", "private")
        assert v.lenz_score == 2 and isinstance(v.lenz_score, int)
        assert v.warnings

    def test_every_in_flight_state_parses(self):
        queued = ReviewFull.model_validate(_load("review_queued.json"))
        assert queued.status == "queued" and queued.summary.claims_selected is None
        assert queued.summary.assessments is None and queued.claims == [] and queued.issues == []
        assert queued.outcome is None and queued.poll_after_seconds == 10

        assessing = ReviewFull.model_validate(_load("review_assessing.json"))
        assert [c.assessment.status for c in assessing.claims] == ["completed", "completed", "running", "running"]
        assert assessing.claims[3].result is None and assessing.claims[3].escalation is None

        verifying = ReviewFull.model_validate(_load("review_verifying.json"))
        assert verifying.claims[3].verification.status == "processing"
        assert verifying.claims[3].verification.verdict is None
        assert verifying.summary.verifications.planned == 1

    def test_failed_states(self):
        no_claim = ReviewFull.model_validate(_load("review_failed_no_claim.json"))
        assert no_claim.outcome == "unchecked"
        assert no_claim.failure.failure_reason == "no_claim"
        assert no_claim.failure.retryable is False
        assert no_claim.failure.hint

        credits = ReviewFull.model_validate(_load("review_failed_insufficient_credits.json"))
        assert credits.failure.failure_reason == "insufficient_credits"
        assert credits.summary.claims_selected == 4

    def test_incomplete_review_with_a_capped_quick_issue_and_a_failed_row(self):
        review = ReviewFull.model_validate(_load("review_incomplete.json"))
        assert review.outcome == "incomplete"
        assert [i.claim_index for i in review.issues] == [0, 3, 2]
        quick = review.issues[2]
        assert quick.source == "assessment"
        assert quick.verification_id is None and quick.suggested_rewrite is None
        assert quick.escalation.disposition == "cap"
        (failed,) = review.failures
        assert failed.stage == "assessment"
        assert failed.failure.failure_class == "upstream_unavailable" and failed.failure.retryable is True
        assert review.claims[1].assessment.error_code == "timeout"

    def test_the_quickstart_recipe_reads(self):
        # The quickstart's Python tab, verbatim apart from the client call.
        review = ReviewFull.model_validate(_load("review_incomplete.json"))
        lines = []
        for i in review.issues:
            lines.append((i.verdict, i.confidence, i.claim))
            if i.suggested_rewrite:
                lines.append(("  Suggested rewrite:", i.suggested_rewrite))
        capped = [{"claim": c.claim} for c in review.claims if c.escalation and c.escalation.disposition == "cap"]
        deep = next((i for i in review.issues if i.verification_id), None)
        assert len(lines) == 4
        assert capped == [{"claim": review.claims[2].claim}]
        assert deep is not None and deep.verification_id == "c9b769e1"

    def test_unknown_values_pass_through(self):
        # Every enum-shaped field is a plain string: a disposition, status or
        # error code the API adds later must not break a released SDK.
        body = _load("review_completed.json")
        body["status"] = "archived"
        body["claims"][0]["escalation"]["disposition"] = "account_cap_v2"
        body["claims"][0]["assessment"]["error_code"] = "new_code"
        body["new_top_level_field"] = 1
        review = ReviewFull.model_validate(body)
        assert review.status == "archived"
        assert review.claims[0].escalation.disposition == "account_cap_v2"


# ── wait ────────────────────────────────────────────────────────────────────


def _sequence_raw(*bodies: dict) -> list[httpx.Response]:
    return [httpx.Response(200, json=b) for b in bodies]


def _sequence(*names: str) -> list[httpx.Response]:
    return [httpx.Response(200, json=_load(n)) for n in names]


class TestReviewAndWait:
    def test_polls_to_completed_and_fires_on_update_only_on_change(self, client, no_sleep):
        updates: list[str] = []
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").mock(
                side_effect=_sequence(
                    "review_queued.json",
                    "review_queued.json",
                    "review_assessing.json",
                    "review_verifying.json",
                    "review_verifying.json",
                    "review_completed.json",
                )
            )
            review = client.review_and_wait("draft", on_update=lambda rv: updates.append(rv.status))
        assert isinstance(review, ReviewFull)
        assert review.outcome == "issues_found"
        assert updates == ["queued", "assessing", "verifying", "completed"]
        # poll_after_seconds: 10 while queued/assessing, 15 while verifying
        assert no_sleep == [10, 10, 10, 15, 15]

    def test_forwards_submit_kwargs(self, client, no_sleep):
        with respx.mock(base_url=BASE) as r:
            post = r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").respond(200, json=_load("review_completed.json"))
            client.review_and_wait(text="draft", max_verifications=2)
        assert json.loads(post.calls.last.request.content)["escalate"] == {"max_verifications": 2}

    def test_poll_interval_has_a_five_second_floor(self, client, no_sleep):
        fast = _load("review_assessing.json")
        fast["poll_after_seconds"] = 0
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").mock(
                side_effect=[httpx.Response(200, json=fast), httpx.Response(200, json=_load("review_completed.json"))]
            )
            client.review_and_wait("draft")
        assert no_sleep == [5]

    def test_waits_the_reviews_own_hint_when_it_is_longer_than_the_default(self, client, no_sleep):
        slow = _load("review_assessing.json")
        slow["poll_after_seconds"] = 25
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").mock(
                side_effect=[httpx.Response(200, json=slow), httpx.Response(200, json=_load("review_completed.json"))]
            )
            client.review_and_wait("draft")
        assert no_sleep == [25]

    def test_a_missing_poll_hint_key_uses_a_default(self, client, no_sleep):
        body = _load("review_assessing.json")
        del body["poll_after_seconds"]
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").mock(
                side_effect=[httpx.Response(200, json=body), httpx.Response(200, json=_load("review_completed.json"))]
            )
            client.review_and_wait("draft")
        assert no_sleep == [10]

    def test_a_missing_poll_hint_uses_a_default(self, client, no_sleep):
        body = _load("review_assessing.json")
        body["poll_after_seconds"] = None
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").mock(
                side_effect=[httpx.Response(200, json=body), httpx.Response(200, json=_load("review_completed.json"))]
            )
            client.review_and_wait("draft")
        assert no_sleep == [10]

    @pytest.mark.parametrize(
        ("fixture", "code", "retryable"),
        [
            ("review_failed_no_claim.json", "no_claim", False),
            ("review_failed_insufficient_credits.json", "insufficient_credits", False),
        ],
    )
    def test_failed_terminal_raises_review_failed(self, client, no_sleep, fixture, code, retryable):
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            # the recorded failure, served as this review
            failed = dict(_load(fixture), review_id="442b6aa9")
            r.get("/reviews/442b6aa9").mock(side_effect=_sequence_raw(_load("review_queued.json"), failed))
            with pytest.raises(ReviewFailed) as exc:
                client.review_and_wait("draft")
        err = exc.value
        assert isinstance(err, LenzPipelineError)
        assert err.review_id == "442b6aa9"
        assert err.error_code == code
        assert err.failure_reason == code
        assert err.retryable is retryable
        assert err.hint and err.hint == err.review.failure.hint
        assert isinstance(err.review, ReviewFull) and err.review.outcome == "unchecked"

    def test_timeout_raises_with_the_last_body(self, client, monkeypatch):
        clock = [0.0]
        AnyClient.current.install_clock(clock)  # type: ignore[union-attr]
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            get = r.get("/reviews/442b6aa9").respond(200, json=_load("review_verifying.json"))
            with pytest.raises(ReviewTimeout) as exc:
                client.review_and_wait("draft", timeout=40)
        err = exc.value
        assert isinstance(err, LenzTimeoutError)
        assert err.review_id == "442b6aa9"
        assert isinstance(err.partial, ReviewFull) and err.partial.status == "verifying"
        # never sleeps past the deadline, and starts no poll once it is spent
        # (3.0; 2.x polled once more at the deadline, past it)
        assert clock[0] == 40
        assert get.call_count == 3

    def test_timeout_before_any_body_has_no_partial(self, client, monkeypatch):
        clock = [0.0]
        AnyClient.current.install_clock(clock)  # type: ignore[union-attr]
        monkeypatch.setattr("lenz_io.client._retry_sleep", lambda attempt: 0)
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").mock(side_effect=httpx.ConnectError("down"))
            with pytest.raises(ReviewTimeout) as exc:
                client.review_and_wait("draft", timeout=12)
        assert exc.value.partial is None

    def test_transient_poll_errors_are_retried(self, client, no_sleep):
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").mock(
                side_effect=[httpx.Response(500)] * 4 + [httpx.Response(200, json=_load("review_completed.json"))]
            )
            review = client.review_and_wait("draft")
        assert review.status == "completed"

    def test_one_request_per_poll_bounded_by_the_deadline(self, client, no_sleep):
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            get = r.get("/reviews/442b6aa9").mock(
                side_effect=[httpx.Response(502), httpx.Response(200, json=_load("review_completed.json"))]
            )
            client.review_and_wait("draft", timeout=20)
        # the 502 was not retried inside the poll: the next poll read it
        assert get.call_count == 2
        assert no_sleep == [10]
        read_timeout = get.calls[0].request.extensions["timeout"]["read"]
        assert read_timeout <= 20

    @pytest.mark.parametrize(("stated", "slept"), [("45", 45), ("3600", 60)])
    def test_a_proxy_503_while_polling_waits_what_it_states_capped(self, client, no_sleep, stated, slept):
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").mock(
                side_effect=[
                    httpx.Response(503, text="Service Unavailable", headers={"Retry-After": stated}),
                    httpx.Response(200, json=_load("review_completed.json")),
                ]
            )
            client.review_and_wait("draft")
        assert no_sleep == [slept]

    def test_a_429_while_polling_waits_what_it_states(self, client, no_sleep):
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").mock(
                side_effect=[
                    httpx.Response(429, json={"detail": "slow down"}, headers={"Retry-After": "40"}),
                    httpx.Response(200, json=_load("review_completed.json")),
                ]
            )
            assert client.review_and_wait("draft").status == "completed"
        assert no_sleep == [40]

    def test_an_unreadable_body_is_read_again(self, client, no_sleep):
        bad = _load("review_verifying.json")
        bad["credits"] = None
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").mock(side_effect=_sequence_raw(bad, _load("review_completed.json")))
            assert client.review_and_wait("draft").status == "completed"

    @pytest.mark.parametrize(
        "stray",
        [
            {"status": "completed"},
            dict(_load("review_completed.json"), review_id="deadbeef"),
            {k: v for k, v in _load("review_completed.json").items() if k != "issues"},
            dict(_load("review_completed.json"), claims=None),
        ],
    )
    def test_only_this_reviews_full_body_is_accepted(self, client, no_sleep, stray):
        # A proxy's or another review's 200 must not end the wait.
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").mock(side_effect=_sequence_raw(stray, _load("review_completed.json")))
            review = client.review_and_wait("draft")
        assert review.review_id == "442b6aa9" and len(review.issues) == 2

    def test_failed_review_without_a_failure_block(self, client, no_sleep):
        body = dict(_load("review_failed_no_claim.json"), review_id="442b6aa9")
        body["failure"] = None
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").respond(200, json=body)
            with pytest.raises(ReviewFailed) as exc:
                client.review_and_wait("draft")
        assert exc.value.error_code == ""
        assert exc.value.retryable is None

    def test_a_partial_failure_block_parses(self):
        body = _load("review_failed_no_claim.json")
        body["failure"] = {"failure_reason": None, "failure_class": None, "retryable": None, "docs_url": None}
        assert ReviewFull.model_validate(body).failure.failure_reason is None

    def test_non_transient_poll_errors_raise(self, client, no_sleep):
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").respond(404, json={"detail": "Review not found.", "code": "not_found"})
            with pytest.raises(Exception) as exc:
                client.review_and_wait("draft")
        assert not isinstance(exc.value, ReviewTimeout)
        assert exc.value.status_code == 404

    def test_on_update_errors_do_not_stop_the_wait(self, client, no_sleep):
        def boom(_review):
            raise RuntimeError("caller bug")

        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").mock(side_effect=_sequence("review_queued.json", "review_completed.json"))
            assert client.review_and_wait("draft", on_update=boom).status == "completed"

    def test_on_update_gets_a_copy(self, client, no_sleep):
        seen: list[ReviewFull] = []

        def mutate(review):
            review.issues.clear()
            seen.append(review)

        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").respond(200, json=_load("review_completed.json"))
            review = client.review_and_wait("draft", on_update=mutate)
        assert len(review.issues) == 2 and seen[0].issues == []

    def test_silent_without_on_update(self, client, no_sleep, capsys):
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").respond(200, json=_load("review_completed.json"))
            client.review_and_wait("draft")
        assert capsys.readouterr() == ("", "")


# ── webhooks ────────────────────────────────────────────────────────────────

SECRET = "whsec_test"


def _signed(payload: dict) -> tuple[bytes, dict[str, str]]:
    payload = dict(payload, delivered_at=datetime.now(timezone.utc).isoformat())
    raw = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
    return raw, {"X-Lenz-Signature": sig}


class TestWebhooks:
    def test_review_completed(self):
        raw, headers = _signed(_load("review_webhook_completed.json"))
        event = LenzWebhooks(secret=SECRET).parse(raw, headers)
        assert isinstance(event, ReviewEvent)
        assert event.event == "review.completed"
        assert event.event_id == "evt_a43e6ae7646f275d92f15223"
        assert event.review_id == "442b6aa9"
        assert event.status == "completed"
        assert isinstance(event.review, ReviewFull)
        assert event.review.issues[0].suggested_rewrite

    def test_review_failed(self):
        raw, headers = _signed(_load("review_webhook_failed.json"))
        event = LenzWebhooks(secret=SECRET).parse(raw, headers)
        assert isinstance(event, ReviewEvent)
        assert event.event == "review.failed"
        assert event.review.failure.failure_reason == "no_claim"

    def test_event_id_is_stable_across_attempts(self):
        first = parse_webhook(_load("review_webhook_completed.json"))
        retry = parse_webhook(dict(_load("review_webhook_completed.json"), attempt=3))
        assert first.event_id == retry.event_id
        assert (first.attempt, retry.attempt) == (1, 3)

    def test_parse_webhook_accepts_bytes_str_and_dict(self):
        payload = _load("review_webhook_completed.json")
        for body in (json.dumps(payload).encode(), json.dumps(payload), payload):
            assert isinstance(parse_webhook(body), ReviewEvent)

    def test_verification_events_are_unchanged(self):
        event = parse_webhook(
            {"event": "verification.completed", "task_id": "t", "verification_id": "abcd1234", "result": {}}
        )
        assert isinstance(event, VerificationCompleted)

    def test_unknown_events_parse_as_the_base_event(self):
        event = parse_webhook({"event": "review.archived", "task_id": "t"})
        assert type(event).__name__ == "WebhookEvent"
        assert event.event == "review.archived"

    def test_a_malformed_review_body_still_yields_the_event(self):
        payload = _load("review_webhook_completed.json")
        payload["review"] = "not an object"
        event = parse_webhook(payload)
        assert isinstance(event, ReviewEvent)
        assert event.review is None
        assert event.event_id == "evt_a43e6ae7646f275d92f15223"

    def test_a_malformed_attempt_does_not_break_parsing(self):
        event = parse_webhook(dict(_load("review_webhook_completed.json"), attempt="x"))
        assert event.attempt == 1

    def test_parse_webhook_rejects_non_objects(self):
        with pytest.raises(ValueError):
            parse_webhook(b"[1, 2]")


def test_review_names_are_public():
    import lenz_io
    import lenz_io.models

    exported = (
        "ReviewStarted",
        "ReviewFull",
        "ReviewIssues",
        "ReviewIssue",
        "ReviewClaim",
        "ReviewFailure",
        "Escalation",
        "EscalationPolicy",
        "FailureBlock",
        "ReviewEvent",
        "ReviewFailed",
        "ReviewTimeout",
        "parse_webhook",
    )
    for name in exported:
        assert name in lenz_io.__all__, name
    # Shapes a caller receives but never constructs or annotates: importable
    # from lenz_io.models, and kept out of the top-level semver promise.
    nested = (
        "ReviewEnvelope",
        "ReviewResult",
        "ReviewAssessment",
        "ReviewVerification",
        "ReviewSummary",
        "ReviewCredits",
        "ReviewAssessmentCounts",
        "ReviewVerificationCounts",
    )
    for name in nested:
        assert name not in lenz_io.__all__, name
        assert name in lenz_io.models.__all__, name
    assert Lenz.review.__doc__ and Lenz.get_review.__doc__ and Lenz.review_and_wait.__doc__


# ── citations ───────────────────────────────────────────────────────────────


class TestCitations:
    """The citation check: the request's ``citations`` option, sent only when
    asked for, and the rows, issues, failures and counts it adds to the body."""

    def _body(self, client, **kw) -> dict:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            client.review("draft", idempotency_key="k", **kw)
        return json.loads(route.calls.last.request.content)

    def test_not_asked_sends_nothing_and_the_body_is_as_before(self, client):
        body = self._body(client)
        assert body == {"text": "draft", "visibility": "private"}
        # None and 0 both mean no citation check: nothing is sent.
        assert self._body(client, max_citations=None) == body
        assert self._body(client, max_citations=0) == body

    def test_max_citations_is_sent_inside_escalate(self, client):
        body = self._body(client, max_citations=10)
        assert body["escalate"] == {"max_citations": 10}
        assert "citations" not in body

    def test_citations_only_review_sends_max_assessments_zero(self, client):
        body = self._body(client, max_citations=20, max_assessments=0)
        assert body["escalate"] == {"max_assessments": 0, "max_citations": 20}

    def test_every_row_state_parses(self):
        review = ReviewFull.model_validate(_load("review_citations_constructed.json"))
        assert review.policy.max_citations == 10
        assert review.more_claims == []
        assert [m.index for m in review.more_citations or []] == [10]
        more = (review.more_citations or [])[0]
        assert more.sentence and more.position is not None and more.cited_url
        s = review.summary
        assert (s.citations_found, s.citations_selected, s.citation_limit, s.citation_limit_reached) == (
            23,
            10,
            10,
            True,
        )
        assert s.citation_checks is not None
        assert (s.citation_checks.checked, s.citation_checks.unchecked, s.citation_checks.failed) == (6, 3, 1)
        assert s.citation_issues == len(review.citation_issues) == 6
        assert s.citations_skipped is None
        by_index = {c.index: c for c in review.citations}
        assert by_index[0].result.finding == "contradicted" and by_index[0].check.snippet
        assert by_index[1].quotes == ["the best in a decade"] and by_index[1].check.quote == "not_in_source"
        assert by_index[1].check.missing_quote == "the best in a decade"
        assert by_index[0].check.missing_quote is None
        assert review.citation_issues[3].missing_quote == "the best in a decade"
        assert by_index[2].result.finding == "partly_supported" and by_index[2].result.is_issue
        assert by_index[3].check.unchecked_reason == "partial_text" and by_index[3].check.hint
        doi = by_index[4]
        assert doi.doi == "10.1038/nature12373" and doi.check.doi_registered is True
        assert doi.check.registered.year == 2013 and doi.check.registered.authors[0] == "Kucsko"
        assert doi.check.metadata_differences[0].field == "year"
        assert by_index[5].statement is None and by_index[5].position is None
        # our failure, a finding established: the finding stands, the failure rides it
        assert by_index[6].check.status == "failed" and by_index[6].result.finding == "page_not_found"
        # our failure, nothing established
        assert by_index[7].result is None and by_index[7].check.failure.retryable is True
        assert [i.finding for i in review.citation_issues] == [
            "doi_not_found",
            "page_not_found",
            "contradicted",
            "quote_not_in_source",
            "partly_supported",
            "metadata_mismatch",
        ]
        assert review.citation_issues[1].failure is not None
        assert [f.citation_index for f in review.citation_failures] == [7]
        assert review.issues == [] and review.outcome == "incomplete"

    def test_waiting_rows_have_no_result(self):
        pending = ReviewFull.model_validate(_load("review_citations_pending.json"))
        assert pending.status == "verifying" and pending.outcome is None
        assert {(c.check.status, c.result) for c in pending.citations} == {("pending", None)}
        running = ReviewFull.model_validate(_load("review_citations_verifying.json"))
        assert all(c.result is None for c in running.citations if c.check.status == "running")
        assert all(c.result is not None for c in running.citations if c.check.status == "completed")
        assert {c.check.status for c in running.citations} == {"running", "completed"}

    def test_a_recorded_review_reads_through(self):
        review = ReviewFull.model_validate(_load("review_citations_completed.json"))
        assert review.status == "completed" and review.outcome == "issues_found"
        assert review.issues == [] and review.claims == []
        s = review.summary
        assert s.citation_checks is not None
        assert (
            s.citations_selected == s.citation_checks.checked + s.citation_checks.unchecked + s.citation_checks.failed
        )
        assert s.citation_issues == len(review.citation_issues)
        findings = {c.result.finding for c in review.citations if c.result}
        assert {
            "supported",
            "contradicted",
            "page_not_found",
            "metadata_mismatch",
            "doi_not_found",
            "unchecked",
        } <= findings
        reasons = {c.check.unchecked_reason for c in review.citations if c.check.unchecked_reason}
        assert {"no_statement", "unsupported_site", "invalid_url", "partial_text"} <= reasons
        supported = next(c for c in review.citations if c.result and c.result.finding == "supported")
        assert supported.check.snippet and supported.check.page_read == "full" and not supported.result.is_issue
        doi = next(c for c in review.citations if c.result and c.result.finding == "metadata_mismatch")
        assert doi.check.registered is not None and doi.check.metadata_differences

    def test_a_recorded_quote_finding_names_the_missing_excerpt(self):
        review = ReviewFull.model_validate(_load("review_citations_quote.json"))
        issue = next(i for i in review.citation_issues if i.finding == "quote_not_in_source")
        assert issue.missing_quote and issue.missing_quote in issue.quotes
        row = review.citations[issue.citation_index]
        assert row.check.quote == "not_in_source" and row.check.missing_quote == issue.missing_quote

    def test_issues_view_carries_the_citation_lists(self):
        review = ReviewIssues.model_validate(_load("review_citations_completed_issues.json"))
        full = ReviewFull.model_validate(_load("review_citations_completed.json"))
        assert [i.finding for i in review.citation_issues] == [i.finding for i in full.citation_issues]
        assert review.citation_failures == [] and not hasattr(review, "citations")

    @pytest.mark.parametrize("name", ["review_completed.json", "review_failed_no_claim.json"])
    def test_a_body_without_the_citation_keys_parses(self, name):
        body = _load(name)
        assert not any(k.startswith("citation") for k in body)
        review = ReviewFull.model_validate(body)
        assert (review.citations, review.citation_issues, review.citation_failures) == ([], [], [])
        assert review.policy.max_citations is None
        assert review.more_claims is None and review.more_citations is None
        s = review.summary
        assert (s.citations_found, s.citations_selected, s.citation_limit, s.citation_limit_reached) == (
            None,
            None,
            None,
            None,
        )
        assert (s.citation_checks, s.citation_issues, s.citations_skipped) == (None, 0, None)

    def test_the_webhook_carries_the_citation_keys(self):
        payload = dict(_load("review_webhook_completed.json"), review=_load("review_citations_constructed.json"))
        payload["review_id"] = payload["review"]["review_id"]
        raw, headers = _signed(payload)
        for event in (LenzWebhooks(secret=SECRET).parse(raw, headers), parse_webhook(payload)):
            assert isinstance(event, ReviewEvent)
            assert len(event.review.citations) == 10
            assert event.review.citation_issues[0].finding == "doi_not_found"
            assert event.review.citation_failures[0].citation_index == 7

    def test_missing_quote_defaults_to_none_on_a_body_without_it(self):
        body = _load("review_citations_constructed.json")
        del body["citations"][1]["check"]["missing_quote"]
        del body["citation_issues"][3]["missing_quote"]
        review = ReviewFull.model_validate(body)
        assert review.citations[1].check.missing_quote is None
        assert review.citation_issues[3].missing_quote is None

    def test_an_unchecked_reason_passes_through_as_a_string(self):
        body = _load("review_citations_constructed.json")
        body["citations"][3]["check"]["unchecked_reason"] = "inconclusive"
        body["citations"][3]["check"]["page_read"] = "a_value_added_later"
        row = ReviewFull.model_validate(body).citations[3]
        assert (row.check.unchecked_reason, row.check.page_read) == ("inconclusive", "a_value_added_later")


def test_a_recorded_review_lists_what_it_found_past_its_caps():
    review = ReviewFull.model_validate(_load("review_citations_more.json"))
    assert review.policy.max_assessments == 0 and review.policy.max_citations == 4
    assert review.more_claims is not None and len(review.more_claims) == 4
    assert review.more_citations is not None and len(review.more_citations) == 6
    assert all(m.sentence for m in review.more_citations)


# ── claim positions ─────────────────────────────────────────────────────────


def test_a_located_review_says_where_the_draft_makes_each_claim():
    review = ReviewFull.model_validate(_load("review_completed_located.json"))
    assert review.claims and all(c.positions for c in review.claims)
    first = review.claims[0].positions
    assert first is not None
    assert (first[0].start, first[0].end, first[0].text) == (2, 49, review.claims[0].claim)
    assert review.more_claims is not None and review.more_claim_locations is not None
    assert [loc.claim for loc in review.more_claim_locations] == review.more_claims
    located = review.more_claim_locations[0]
    assert isinstance(located, ClaimLocation)
    assert located.positions is not None and located.positions[0].start == 315


def test_null_positions_parse_as_none():
    """Claims that could not be located, or a zero-retention draft that is
    gone: ``positions`` is null; before the draft is read,
    ``more_claim_locations`` is null."""
    body = _load("review_completed_located.json")
    for c in body["claims"]:
        c["positions"] = None
    body["more_claim_locations"][0]["positions"] = None
    review = ReviewFull.model_validate(body)
    assert all(c.positions is None for c in review.claims)
    assert review.more_claim_locations is not None
    assert review.more_claim_locations[0].positions is None
    body["more_claim_locations"] = None
    assert ReviewFull.model_validate(body).more_claim_locations is None


def test_a_url_review_carries_passages_without_offsets():
    """A URL draft: every position has ``start``/``end`` null and the passage
    in ``text``, as ``/extract`` does for a URL."""
    body = _load("review_completed_located.json")
    for c in body["claims"]:
        for pos in c["positions"]:
            pos["start"] = pos["end"] = None
    review = ReviewFull.model_validate(body)
    for c in review.claims:
        assert c.positions
        for pos in c.positions:
            assert pos.start is None and pos.end is None and pos.text


def test_an_older_server_without_positions_parses():
    body = _load("review_completed_located.json")
    for c in body["claims"]:
        del c["positions"]
    del body["more_claim_locations"]
    review = ReviewFull.model_validate(body)
    assert all(c.positions is None for c in review.claims)
    assert review.more_claim_locations is None
    issues = ReviewIssues.model_validate(_load("review_completed_issues.json"))
    assert issues.more_claim_locations is None


def test_the_retired_more_claim_positions_key_is_not_a_field():
    assert "more_claim_positions" not in ReviewFull.model_fields
    assert "more_claim_positions" not in ReviewIssues.model_fields


def test_the_issues_view_carries_more_claim_locations():
    body = _load("review_completed_located.json")
    body["view"] = "issues"
    del body["claims"]
    issues = ReviewIssues.model_validate(body)
    assert issues.more_claim_locations is not None
    (located,) = issues.more_claim_locations
    assert located.claim == "The plant opened in 2019."
    assert located.positions is not None and located.positions[0].text == "The plant opened in 2019."


# ── suggested edits ─────────────────────────────────────────────────────────


class TestSuggestedEdits:
    def _body(self, client, **kw) -> dict:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            client.review("draft", idempotency_key="k", **kw)
        return json.loads(route.calls.last.request.content)

    def test_not_asked_sends_nothing_and_the_body_is_as_before(self, client):
        body = self._body(client)
        assert body == {"text": "draft", "visibility": "private"}
        assert self._body(client, suggest_edits=False) == body

    def test_asked_is_sent_at_top_level(self, client):
        only_edits = self._body(client, suggest_edits=True)
        assert only_edits["suggest_edits"] is True
        assert "escalate" not in only_edits
        both = self._body(client, suggest_edits=True, max_verifications=2)
        assert both["suggest_edits"] is True
        assert both["escalate"] == {"max_verifications": 2}

    def test_the_block_parses_on_the_claim_row_and_its_issue(self):
        from lenz_io import SuggestedEdit, SuggestedEdits

        review = ReviewFull.model_validate(_load("review_completed_suggested_edits.json"))
        assert review.policy.suggest_edits is True
        block = review.claims[0].suggested_edits
        assert isinstance(block, SuggestedEdits) and block.status == "completed"
        (edit,) = block.edits or []
        assert isinstance(edit, SuggestedEdit)
        assert (edit.position, edit.start, edit.end, edit.text, edit.replacement) == (0, 23, 26, "20%", "15%")
        # Placed inside the passage it names, in the text as sent.
        position = (review.claims[0].positions or [])[edit.position]
        assert position.start <= edit.start < edit.end <= position.end
        assert review.issues[0].suggested_edits == block

    def test_applying_the_edits_to_the_text_as_sent(self):
        review = ReviewFull.model_validate(_load("review_completed_suggested_edits.json"))
        position = (review.claims[0].positions or [])[0]
        # The passage is the slice of the text as sent at the position.
        sent = " " * (position.start or 0) + (position.text or "")
        chars = list(sent)
        for e in sorted(review.claims[0].suggested_edits.edits or [], key=lambda e: e.start, reverse=True):
            assert "".join(chars[e.start : e.end]) == e.text
            chars[e.start : e.end] = list(e.replacement)
        assert "".join(chars).strip() == (position.text or "").replace("20%", "15%")

    def test_pending_and_absent(self):
        from lenz_io import ReviewClaim, ReviewIssue

        pending = ReviewClaim.model_validate({"suggested_edits": {"status": "pending", "edits": None}})
        assert pending.suggested_edits is not None and pending.suggested_edits.edits is None
        # From a server that predates the field, or a review that did not ask.
        assert ReviewClaim.model_validate({}).suggested_edits is None
        assert ReviewIssue.model_validate({}).suggested_edits is None

    def test_the_quick_checks_rewrite_on_the_assessment(self):
        from lenz_io.models import ReviewAssessment

        body = _load("review_completed_suggested_edits.json")
        body["claims"][0]["assessment"]["suggested_rewrite"] = "Mercury is the closest planet to the Sun."
        review = ReviewFull.model_validate(body)
        assert review.claims[0].assessment.suggested_rewrite == "Mercury is the closest planet to the Sun."
        # From a server that predates the field, or a review that did not ask.
        assert ReviewAssessment.model_validate({"status": "completed"}).suggested_rewrite is None


class TestReviewFileAndExport:
    """Tests for review_file, review_file_and_wait, wait_for_review, and export_review."""

    def test_review_file_path(self, client, tmp_path: Path):
        file_path = tmp_path / "document.docx"
        file_path.write_bytes(b"PK\x03\x04fake docx content")

        with respx.mock(base_url="https://lenz.io/api/v1") as respx_mock:
            route = respx_mock.post("/review/file").respond(
                202,
                json={"status": "queued", "review_id": "rev_docx_123", "kept": True},
            )
            started = client.review_file(
                file_path,
                max_assessments=10,
                max_citations=5,
                suggest_edits=True,
                escalate={"verdicts": ["False"], "depth": "standard"},
            )
            assert isinstance(started, ReviewStarted)
            assert started.review_id == "rev_docx_123"
            assert started.status == "queued"
            assert started.kept is True
            assert route.called
            req = route.calls.last.request
            assert "multipart/form-data" in req.headers.get("content-type", "")
            # Check form fields
            content = req.content
            assert b"document.docx" in content
            assert b"fake docx content" in content
            assert b'name="escalate"' in content
            assert b'"max_assessments": 10' in content
            assert b'"max_citations": 5' in content
            assert b'name="suggest_edits"\r\n\r\ntrue' in content
            assert b'"suggest_edits":' not in content
            assert b'"verdicts": ["False"]' in content
            assert b'name="max_assessments"' not in content

    def test_review_file_bytes_and_stream(self, client):
        import io

        data = b"%PDF-1.4 fake pdf"
        with respx.mock(base_url="https://lenz.io/api/v1") as respx_mock:
            route = respx_mock.post("/review/file").respond(
                202,
                json={"status": "queued", "review_id": "rev_pdf_456"},
            )
            started = client.review_file(data, filename="test.pdf", start_page=2, end_page=8)
            assert started.review_id == "rev_pdf_456"
            content = route.calls.last.request.content
            assert b'name="start_page"\r\n\r\n2' in content
            assert b'name="end_page"\r\n\r\n8' in content

            stream = io.BytesIO(data)
            stream.name = "test_stream.pdf"
            started2 = client.review_file(stream)
            assert started2.review_id == "rev_pdf_456"

    def test_review_file_page_range_validation_errors(self, client, tmp_path: Path):
        from lenz_io.errors import LenzUsageError

        pdf_path = tmp_path / "paper.pdf"
        pdf_path.write_bytes(b"%PDF-1.4 fake pdf")
        docx_path = tmp_path / "paper.docx"
        docx_path.write_bytes(b"PK\x03\x04fake docx")

        with pytest.raises(LenzUsageError) as exc_info:
            client.review_file(pdf_path, start_page=0)
        assert exc_info.value.param == "start_page"

        with pytest.raises(LenzUsageError) as exc_info:
            client.review_file(pdf_path, end_page=301)
        assert exc_info.value.param == "end_page"

        with pytest.raises(LenzUsageError) as exc_info:
            client.review_file(pdf_path, start_page=5, end_page=2)
        assert exc_info.value.param == "start_page"

        with pytest.raises(LenzUsageError) as exc_info:
            client.review_file(docx_path, start_page=1, end_page=3)
        assert exc_info.value.param == "start_page"
        assert "only supported for PDF (.pdf) files" in str(exc_info.value)

    def test_review_file_image_formats_and_mime_types(self, client):
        test_cases = [
            ("photo.png", b"\x89PNG\r\n\x1a\nfake", "image/png"),
            ("photo.jpg", b"\xff\xd8\xfffake", "image/jpeg"),
            ("photo.jpeg", b"\xff\xd8\xfffake", "image/jpeg"),
            ("photo.webp", b"RIFF\x00\x00\x00\x00WEBPfake", "image/webp"),
        ]
        for fname, data, expected_mime in test_cases:
            with respx.mock(base_url="https://lenz.io/api/v1") as respx_mock:
                route = respx_mock.post("/review/file").respond(
                    202,
                    json={"status": "queued", "review_id": f"rev_{fname}"},
                )
                started = client.review_file(data, filename=fname)
                assert started.review_id == f"rev_{fname}"
                assert route.called
                req = route.calls.last.request
                content = req.content
                assert fname.encode() in content
                assert f"Content-Type: {expected_mime}".encode() in content
                assert req.extensions["timeout"]["read"] == 90.0

    def test_review_file_audio_formats_and_mime_types(self, client):
        test_cases = [
            ("podcast.mp3", b"ID3fake", "audio/mpeg"),
            ("voice.m4a", b"ftypM4A fake", "audio/mp4"),
            ("audio.wav", b"RIFFfakeWAVE", "audio/wav"),
            ("recording.ogg", b"OggSfake", "audio/ogg"),
            ("session.webm", b"\x1a\x45\xdf\xa3fake", "audio/webm"),
        ]
        for fname, data, expected_mime in test_cases:
            with respx.mock(base_url="https://lenz.io/api/v1") as respx_mock:
                route = respx_mock.post("/review/file").respond(
                    202,
                    json={"status": "queued", "review_id": f"rev_{fname}"},
                )
                started = client.review_file(data, filename=fname)
                assert started.review_id == f"rev_{fname}"
                assert route.called
                req = route.calls.last.request
                content = req.content
                assert fname.encode() in content
                assert f"Content-Type: {expected_mime}".encode() in content
                assert req.extensions["timeout"]["read"] == 150.0

    def test_review_file_validation_errors(self, client, tmp_path: Path):
        from lenz_io.errors import LenzUsageError

        # Missing filename for raw bytes
        with pytest.raises(LenzUsageError) as exc_info:
            client.review_file(b"some bytes")
        assert "filename is required" in str(exc_info.value)

        # Unsupported format (e.g. .xyz or .txt)
        with pytest.raises(LenzUsageError) as exc_info:
            client.review_file(b"some bytes", filename="unsupported.xyz")
        assert (
            "Unsupported file format for review: unsupported.xyz. Only Word (.docx), PDF (.pdf), "
            "image (.png, .jpg, .webp), and audio (.mp3, .m4a, .wav, .ogg, .webm) files are supported."
            == str(exc_info.value)
        )

        with pytest.raises(LenzUsageError) as exc_info:
            client.review_file(b"some bytes", filename="notes.txt")
        assert (
            "Unsupported file format for review: notes.txt. Only Word (.docx), PDF (.pdf), "
            "image (.png, .jpg, .webp), and audio (.mp3, .m4a, .wav, .ogg, .webm) files are supported."
            == str(exc_info.value)
        )

        # Missing file path
        with pytest.raises(LenzUsageError) as exc_info:
            client.review_file(tmp_path / "nonexistent.docx")
        assert "No such file" in str(exc_info.value)

    def test_review_file_and_wait(self, client, no_sleep, tmp_path: Path):
        file_path = tmp_path / "report.pdf"
        file_path.write_bytes(b"%PDF-1.4 fake pdf")

        completed = dict(_load("review_completed.json"), review_id="rev_wait_789")
        with respx.mock(base_url=BASE) as respx_mock:
            route = respx_mock.post("/review/file").respond(
                202,
                json={"status": "queued", "review_id": "rev_wait_789"},
            )
            respx_mock.get("/reviews/rev_wait_789").respond(
                200,
                json=completed,
            )
            res = client.review_file_and_wait(file_path, start_page=2, end_page=4)
            assert isinstance(res, ReviewFull)
            assert res.outcome == "issues_found"
            content = route.calls.last.request.content
            assert b'name="start_page"\r\n\r\n2' in content
            assert b'name="end_page"\r\n\r\n4' in content

    def test_wait_for_review(self, client, no_sleep):
        completed = dict(_load("review_completed.json"), review_id="rev_existing_111")
        with respx.mock(base_url=BASE) as respx_mock:
            respx_mock.get("/reviews/rev_existing_111").respond(
                200,
                json=completed,
            )
            res = client.wait_for_review("rev_existing_111")
            assert isinstance(res, ReviewFull)
            assert res.outcome == "issues_found"

    def test_export_review(self, client):
        docx_bytes = b"PK\x03\x04annotated docx bytes"
        with respx.mock(base_url="https://lenz.io/api/v1") as respx_mock:
            route = respx_mock.get("/reviews/rev_123/export").respond(
                200,
                content=docx_bytes,
                headers={
                    "Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    "Content-Disposition": 'attachment; filename="annotated_report.docx"',
                    "X-Lenz-Export-Source": "original",
                },
            )
            res = client.export_review("rev_123")
            assert isinstance(res, ReviewExport)
            assert res.data == docx_bytes
            assert res.filename == "annotated_report.docx"
            assert res.content_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            assert res.format == "docx"
            assert res.source == "original"
            assert route.calls.last.request.url.params["format"] == "docx"

    def test_export_review_rfc5987(self, client):
        docx_bytes = b"PK\x03\x04annotated docx bytes"
        with respx.mock(base_url="https://lenz.io/api/v1") as respx_mock:
            respx_mock.get("/reviews/rev_456/export").respond(
                200,
                content=docx_bytes,
                headers={
                    "Content-Disposition": "attachment; filename*=UTF-8''my%20annotated%20document.docx",
                    "X-Lenz-Export-Source": "rebuilt",
                },
            )
            res = client.export_review("rev_456")
            assert res.filename == "my annotated document.docx"
            assert res.source == "rebuilt"

    def test_review_file_supplied_sources(self, client, tmp_path: Path):
        file_path = tmp_path / "doc.docx"
        file_path.write_bytes(b"PK\x03\x04fake docx")

        with respx.mock(base_url="https://lenz.io/api/v1") as respx_mock:
            route = respx_mock.post("/review/file").respond(
                202,
                json={"status": "queued", "review_id": "rev_sup_123"},
            )
            client.review_file(
                file_path,
                supplied_sources=[{"text": "Source text", "title": "Doc Title"}],
            )
            assert route.called
            content = route.calls.last.request.content
            assert b'name="supplied_sources"' in content
            assert b'"text": "Source text"' in content
            assert b'"title": "Doc Title"' in content

    def test_review_file_exclude_sources(self, client, tmp_path: Path):
        import io

        from lenz_io.errors import LenzUsageError

        file_path = tmp_path / "doc.docx"
        file_path.write_bytes(b"PK\x03\x04fake docx")

        with respx.mock(base_url="https://lenz.io/api/v1") as respx_mock:
            route = respx_mock.post("/review/file").respond(
                202,
                json={"status": "queued", "review_id": "rev_ex_123"},
            )
            client.review_file(
                file_path,
                exclude_sources=["example.com", "10.1000/xyz"],
            )
            client.review_file(file_path)
            assert route.call_count == 2
            content_with = route.calls[0].request.content
            assert b'name="exclude_sources"' in content_with
            assert b'["example.com", "10.1000/xyz"]' in content_with
            content_without = route.calls[1].request.content
            assert b'name="exclude_sources"' not in content_without

        with respx.mock(base_url="https://lenz.io/api/v1", assert_all_called=False) as respx_mock:
            route = respx_mock.post("/review/file").respond(202, json={"status": "queued", "review_id": "rev_x"})
            with pytest.raises(LenzUsageError) as exc_str:
                client.review_file(file_path, exclude_sources="example.com")  # type: ignore[arg-type]
            assert exc_str.value.code == "invalid_argument"
            assert exc_str.value.param == "exclude_sources"
            with pytest.raises(LenzUsageError) as exc_len:
                client.review_file(file_path, exclude_sources=[f"s{i}.com" for i in range(21)])
            assert exc_len.value.code == "invalid_argument"
            assert exc_len.value.param == "exclude_sources"

            stream = io.BytesIO(b"PK\x03\x04fake docx")
            with pytest.raises(LenzUsageError) as exc_stream:
                client.review_file(stream, filename="doc.docx", exclude_sources=["ok.com", 42])  # type: ignore[list-item]
            assert exc_stream.value.code == "invalid_argument"
            assert exc_stream.value.param == "exclude_sources[1]"
            assert stream.tell() == 0
            assert route.call_count == 0

    def test_review_file_and_wait_forwards_exclude_sources(self, client, no_sleep, tmp_path: Path):
        file_path = tmp_path / "doc.docx"
        file_path.write_bytes(b"PK\x03\x04fake docx")
        completed = _load("review_completed.json")

        with respx.mock(base_url=BASE) as r:
            post = r.post("/review/file").respond(202, json=_load("review_accepted.json"))
            r.get(f"/reviews/{completed['review_id']}").respond(200, json=completed)
            res = client.review_file_and_wait(file_path, exclude_sources=["acme.com"])
        assert res.review_id == completed["review_id"]
        content = post.calls.last.request.content
        assert b'name="exclude_sources"' in content
        assert b'["acme.com"]' in content

    @pytest.mark.sync_only
    def test_review_file_and_wait_omits_exclude_sources_kwarg_for_legacy_subclass(self, no_sleep, tmp_path: Path):
        file_path = tmp_path / "doc.docx"
        file_path.write_bytes(b"PK\x03\x04fake docx")
        seen_kwargs: dict[str, Any] = {}

        class LegacySubclass(Lenz):
            def review_file(self, file: Any, **kwargs: Any) -> ReviewStarted:
                seen_kwargs.clear()
                seen_kwargs.update(kwargs)
                return ReviewStarted.model_validate(_load("review_accepted.json"))

        completed = _load("review_completed.json")
        with respx.mock(base_url=BASE) as r:
            r.get(f"/reviews/{completed['review_id']}").respond(200, json=completed)
            with LegacySubclass(api_key="lenz_test_abc123") as sub:
                sub.review_file_and_wait(file_path)
        assert "exclude_sources" not in seen_kwargs

    def test_review_file_preserves_idempotency_key_on_error(self, client, tmp_path: Path):
        file_path = tmp_path / "doc.docx"
        file_path.write_bytes(b"PK\x03\x04fake docx")

        with respx.mock(base_url="https://lenz.io/api/v1") as respx_mock:
            respx_mock.post("/review/file").respond(500, json={"detail": "server error"})
            with pytest.raises(LenzError) as exc_info:
                client.review_file(file_path, idempotency_key="pinned-idem-key")
            assert exc_info.value.idempotency_key == "pinned-idem-key"

    def test_export_review_invalid_format(self, client):
        from lenz_io.errors import LenzUsageError

        with pytest.raises(LenzUsageError) as exc_info:
            client.export_review("rev_123", format="")
        assert exc_info.value.code == "invalid_argument"

        with pytest.raises(LenzUsageError) as exc_info:
            client.export_review("rev_123", format="   ")
        assert exc_info.value.code == "invalid_argument"

    def test_export_review_docx_invalid_magic_bytes(self, client):
        from lenz_io.errors import LenzInvalidResponseError

        with respx.mock(base_url="https://lenz.io/api/v1") as respx_mock:
            respx_mock.get("/reviews/rev_123/export").respond(
                200,
                content=b"NOT_A_ZIP_FILE",
                headers={"Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
            )
            with pytest.raises(LenzInvalidResponseError):
                client.export_review("rev_123")

    def test_parse_content_disposition_filename_sanitization(self):
        from lenz_io._shared import _parse_content_disposition_filename

        default_fn = "lenz-check-r1.docx"

        # Normal filename
        assert _parse_content_disposition_filename('attachment; filename="report.docx"', default_fn) == "report.docx"

        # Path traversal
        assert (
            _parse_content_disposition_filename('attachment; filename="../../../etc/passwd.docx"', default_fn)
            == "passwd.docx"
        )
        assert (
            _parse_content_disposition_filename(
                'attachment; filename="..\\..\\Windows\\system32\\calc.docx"', default_fn
            )
            == "calc.docx"
        )

        # Traversal only -> fallback
        assert _parse_content_disposition_filename('attachment; filename="../../.."', default_fn) == default_fn

        # NUL byte -> fallback
        assert _parse_content_disposition_filename('attachment; filename="bad\x00file.docx"', default_fn) == default_fn
