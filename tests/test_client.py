"""Lenz sync client behavior — auth, base_url, extract, review, check,
certificates, usage, retry, idempotency, connection reuse.
"""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from lenz_io import (
    Lenz,
    LenzAuthError,
    LenzError,
    LenzGoneError,
    LenzInvalidResponseError,
    LenzMissingKeyError,
    LenzRateLimitError,
    LenzUsageError,
    LenzValidationError,
    Position,
)
from lenz_io._core import API_VERSION, CHECK_TIMEOUT, EXTRACT_TIMEOUT, RETRY_BACKOFF
from lenz_io.errors import MAX_RETRY_AFTER_SLEEP

DEFAULT_BASE = "https://lenz.io/api/v1"


class TestConstruction:
    def test_auth_required_method_without_key_raises_with_clear_message(self, unauth_client: Lenz) -> None:
        with pytest.raises(LenzMissingKeyError) as ei:
            unauth_client.list_reviews()
        assert "/api-credentials" in str(ei.value)

    def test_usage_returns_canonical_usage_model(self, client: Lenz) -> None:
        with respx.mock(base_url=DEFAULT_BASE) as r:
            r.get("/me/usage").respond(
                200,
                json={
                    "plan": "pro",
                    "plan_label": "Pro",
                    "credits": {
                        "total": 1000,
                        "used": 50,
                        "remaining": 950,
                        "extra": 100,
                        "resets_at": "2027-03-01T00:00:00+00:00",
                    },
                    "costs": {"review": 1, "check": 1, "extract": 1},
                    "extract": {"calls_today": 5, "daily_limit": 1000, "unlimited": False},
                    "has_webhook_secret": True,
                },
            )
            u = client.usage()
        assert u.plan == "pro"
        assert u.plan_label == "Pro"
        assert u.credits.remaining == 950
        assert u.credits.extra == 100
        assert u.costs["check"] == 1
        assert u.extract.calls_today == 5
        assert u.has_webhook_secret is True

    def test_base_url_override_and_api_version_header(self, custom_base_client: Lenz) -> None:
        with respx.mock(base_url="http://localhost:8001/api/v1") as r:
            route = r.get("/me/usage").respond(200, json={"plan": "free"})
            u = custom_base_client.usage()
        assert u.plan == "free"
        assert route.calls.last.request.headers["X-Lenz-API-Version"] == API_VERSION == "2027-02-01"

    def test_lenz_api_key_env_var_picked_up(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LENZ_API_KEY", "lenz_env_key")
        with Lenz() as c, respx.mock(base_url=DEFAULT_BASE) as r:
            route = r.get("/me/usage").respond(200, json={"plan": "free"})
            c.usage()
        assert route.calls.last.request.headers["Authorization"] == "Bearer lenz_env_key"


class TestExtract:
    def test_extract_no_match_and_ready_statements(self, client: Lenz) -> None:
        with respx.mock(base_url=DEFAULT_BASE) as r:
            r.post("/extract").respond(200, json={"status": "no_match", "statements": [], "language": "en"})
            out = client.extract(text="...", focus="claims about cricket")
        assert out.status == "no_match" and out.statements == []

        text = "A rose 5%. A rose 5% again."
        with respx.mock(base_url=DEFAULT_BASE) as r:
            r.post("/extract").respond(
                200,
                json={
                    "status": "ready",
                    "statements": [
                        {
                            "statement": "A rose 5%.",
                            "positions": [
                                {"start": 0, "end": 10, "text": "A rose 5%."},
                                {"start": 11, "end": 20, "text": "A rose 5%"},
                            ],
                        }
                    ],
                    "language": "en",
                },
            )
            located = client.extract(text=text, locate=True)
        assert len(located.statements) == 1
        assert located.statements[0].positions is not None
        assert all(isinstance(p, Position) for p in located.statements[0].positions)
        assert [text[p.start : p.end] for p in located.statements[0].positions] == ["A rose 5%.", "A rose 5%"]

    @pytest.mark.parametrize("locate", [True, False])
    def test_extract_explicit_locate_and_context(self, client: Lenz, locate: bool) -> None:
        with respx.mock(base_url=DEFAULT_BASE) as r:
            route = r.post("/extract").respond(200, json={"status": "ready", "statements": []})
            client.extract(text="She won in 2024.", locate=locate, context="  About Ada.  ")
        sent = json.loads(route.calls.last.request.content)
        assert sent["locate"] is locate
        assert sent["context"] == "About Ada."
        assert route.calls.last.request.extensions["timeout"]["read"] == EXTRACT_TIMEOUT

    @pytest.mark.parametrize("bad_context", ["", "   \t\n ", 123, True, "\U0001f525" * 1501])
    def test_extract_context_validation_errors(self, client: Lenz, bad_context: object) -> None:
        with pytest.raises(LenzUsageError) as exc:
            client.extract(text="Excerpt.", context=bad_context)  # type: ignore[arg-type]
        assert exc.value.param == "context"

    def test_extract_context_rejected_for_bare_url(self, client: Lenz) -> None:
        with pytest.raises(LenzUsageError) as exc:
            client.extract(text="https://example.com/article", context="Surrounding text")
        assert exc.value.code == "conflicting_input"


class TestChecksAndCertificates:
    def test_check_timeout_floor_and_idempotency(self, client: Lenz) -> None:
        body = {"check_id": "chk_1", "verifier": "fact", "status": "completed", "result": "clean", "findings": []}
        with respx.mock(base_url=DEFAULT_BASE) as r:
            route = r.post("/check").respond(200, json=body)
            client.check("A.")
            first = route.calls.last.request.headers["Idempotency-Key"]
            assert route.calls.last.request.extensions["timeout"]["read"] == CHECK_TIMEOUT
            client.check("A.")
            second = route.calls.last.request.headers["Idempotency-Key"]
            assert first != second
            client.check("A.", idempotency=False)
            assert "Idempotency-Key" not in route.calls.last.request.headers

    def test_list_and_delete_checks_and_reviews(self, client: Lenz) -> None:
        with respx.mock(base_url=DEFAULT_BASE) as r:
            r.get("/checks").respond(
                200,
                json={
                    "items": [{"check_id": "chk_1", "verifier": "fact", "status": "completed"}],
                    "total": 1,
                    "page": 1,
                    "page_size": 20,
                },
            )
            r.delete("/checks/chk_1").respond(200, json={"ok": True})
            r.delete("/reviews/rev_1").respond(200, json={"ok": True})
            listed = client.list_checks(page=1, page_size=20)
            assert listed.total == 1 and listed.items[0].check_id == "chk_1"
            client.delete_check("chk_1")
            client.delete_review("rev_1")

    def test_certificates_list_and_get(self, client: Lenz) -> None:
        with respx.mock(base_url=DEFAULT_BASE) as r:
            r.get("/certificates").respond(
                200,
                json={
                    "items": [{"certificate_id": "cert_1", "status": "covered"}],
                    "total": 1,
                    "page": 1,
                    "page_size": 20,
                },
            )
            r.get("/certificates/cert_1").respond(
                200,
                json={"document_version": 1, "certificate_id": "cert_1", "record_version": "1", "leaf": "abc"},
            )
            cl = client.list_certificates(page=1)
            assert cl.items[0].certificate_id == "cert_1"
            cert = client.get_certificate("cert_1")
            assert cert.certificate_id == "cert_1" and cert.leaf == "abc"


class TestRetryAndErrors:
    def test_retries_5xx_and_429_respecting_retry_after_cap(
        self, client: Lenz, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        slept: list[float] = []
        monkeypatch.setattr("lenz_io.client.time.sleep", slept.append)
        with respx.mock(base_url=DEFAULT_BASE) as r:
            r.get("/me/usage").mock(
                side_effect=[
                    httpx.Response(503, json={"detail": "busy"}),
                    httpx.Response(429, json={"detail": "slow"}, headers={"Retry-After": "12"}),
                    httpx.Response(200, json={"plan": "pro"}),
                ]
            )
            u = client.usage()
        assert u.plan == "pro"
        assert slept == [RETRY_BACKOFF[0], 12]

        slept.clear()
        with respx.mock(base_url=DEFAULT_BASE) as r:
            route = r.get("/me/usage").respond(
                429, json={"detail": "slow"}, headers={"Retry-After": str(MAX_RETRY_AFTER_SLEEP + 30)}
            )
            with pytest.raises(LenzRateLimitError) as exc:
                client.usage()
        assert route.call_count == 1
        assert slept == []
        assert exc.value.retry_after == MAX_RETRY_AFTER_SLEEP + 30

    def test_does_not_retry_4xx_or_internal_500(self, client: Lenz) -> None:
        with respx.mock(base_url=DEFAULT_BASE) as r:
            r401 = r.get("/me/usage").respond(401, json={"detail": "bad"})
            with pytest.raises(LenzAuthError):
                client.usage()
            assert r401.call_count == 1

            r422 = r.post("/extract").respond(422, json={"detail": [{"loc": ["text"], "msg": "bad"}]})
            with pytest.raises(LenzValidationError):
                client.extract(text="x")
            assert r422.call_count == 1

            r410 = r.get("/reviews/rev_1").respond(410, json={"detail": "gone", "code": "purged"})
            with pytest.raises(LenzGoneError):
                client.get_review("rev_1")
            assert r410.call_count == 1

            r500 = r.post("/check").respond(500, json={"detail": "boom", "code": "internal"})
            with pytest.raises(LenzError) as exc:
                client.check("x")
            assert r500.call_count == 1 and exc.value.retryable is False

    def test_non_json_200_raises_invalid_response(self, client: Lenz) -> None:
        with respx.mock(base_url=DEFAULT_BASE) as r:
            r.get("/me/usage").respond(200, text="<html>not json</html>")
            with pytest.raises(LenzInvalidResponseError):
                client.usage()
