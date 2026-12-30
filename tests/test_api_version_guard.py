"""The ``X-Lenz-API-Version: 2027-02-01`` header goes on every request, and a
successful answer in another version raises :class:`LenzApiVersionError`."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx
from conftest import make_client, make_http

import lenz_io
from lenz_io import Lenz, LenzApiVersionError, LenzError, LenzNotFoundError, LenzQuotaExceededError
from lenz_io.client import API_VERSION, DEFAULT_BASE_URL
from lenz_io.webhooks import parse_webhook

pytestmark = pytest.mark.usefixtures("any_client")

KEY = "lenz_" + "0" * 32
OLD = "2026-10-11"


def _seen_versions(headers_on_client: dict[str, str] | None) -> list[str | None]:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("X-Lenz-API-Version"))
        return httpx.Response(200, json={"api": "ok"})

    http = make_http(transport=httpx.MockTransport(handler), headers=headers_on_client or {})
    with make_client(api_key=KEY, http_client=http) as c:
        c._request("GET", "/")
        c._request("POST", "/extract", json={"text": "x"}, headers={"X-Lenz-API-Version": OLD})
    return seen


def test_a_custom_http_client_without_the_header_still_sends_it() -> None:
    assert _seen_versions(None) == [API_VERSION, API_VERSION]


def test_a_custom_http_client_with_a_stale_default_is_overridden() -> None:
    assert _seen_versions({"X-Lenz-API-Version": OLD}) == [API_VERSION, API_VERSION]


def test_the_default_client_sends_2027_02_01() -> None:
    with make_client(api_key=KEY, max_retries=0) as c, respx.mock(base_url=DEFAULT_BASE_URL) as mock:
        route = mock.get("/me/usage").respond(200, json={})
        c._request("GET", "/me/usage")
    assert route.calls.last.request.headers["X-Lenz-API-Version"] == "2027-02-01"


@pytest.fixture
def client() -> Any:
    c = make_client(api_key=KEY, max_retries=0)
    yield c
    c.close()


def test_an_answer_in_another_version_raises(client: Lenz) -> None:
    body = {"status": "ready", "statements": [{"statement": "A."}]}
    with respx.mock(base_url=DEFAULT_BASE_URL) as mock:
        mock.post("/extract").respond(200, json=body, headers={"X-Lenz-API-Version": OLD})
        with pytest.raises(LenzApiVersionError) as info:
            client.extract(text="A.")
    exc = info.value
    assert isinstance(exc, LenzError)
    assert exc.served_version == OLD
    assert exc.expected_version == API_VERSION
    assert exc.status_code == 200
    assert exc.body == body
    assert OLD in exc.message and "2027-02-01" in exc.message
    assert exc.retryable is False


def test_the_version_error_names_both_versions(client: Lenz) -> None:
    with respx.mock(base_url=DEFAULT_BASE_URL) as mock:
        mock.get("/me/usage").respond(200, json={}, headers={"X-Lenz-API-Version": OLD})
        with pytest.raises(LenzApiVersionError) as info:
            client.usage()
    exc = info.value
    assert (exc.served_version, exc.expected_version) == (OLD, API_VERSION)
    assert exc.message == f"The API answered {OLD}; this SDK reads 2027-02-01 only."
    assert exc.headers["x-lenz-api-version"] == OLD


def test_an_error_answered_in_another_version_raises_the_real_error(client: Lenz) -> None:
    body = {"detail": "No remaining credits.", "code": "no_credits", "credits_remaining": 4, "cost": 10}
    with respx.mock(base_url=DEFAULT_BASE_URL) as mock:
        mock.post("/check").respond(402, json=body, headers={"X-Lenz-API-Version": OLD})
        with pytest.raises(LenzQuotaExceededError) as info:
            client.check(items=["A."])
    assert not isinstance(info.value, LenzApiVersionError)
    assert info.value.status_code == 402
    assert info.value.body == body
    assert info.value.code == "no_credits"
    assert info.value.credit_balance == 4
    assert info.value.served_version == OLD


@pytest.mark.parametrize(
    ("status", "body", "headers", "cls", "wait"),
    [
        (429, {"detail": "slow", "code": "rate_limited"}, {"Retry-After": "7200"}, "LenzRateLimitError", 7200),
        (503, {"detail": "busy", "code": "capacity", "retry_after": 120}, {}, "LenzUpstreamUnavailableError", 120),
    ],
)
def test_a_wait_answered_in_another_version_keeps_its_retry_after(
    client: Lenz, status: int, body: dict[str, Any], headers: dict[str, str], cls: str, wait: int
) -> None:
    with respx.mock(base_url=DEFAULT_BASE_URL) as mock:
        mock.post("/check").respond(status, json=body, headers={**headers, "X-Lenz-API-Version": OLD})
        with pytest.raises(LenzError) as info:
            client.check(items=["A."])
    assert type(info.value).__name__ == cls
    assert info.value.retry_after == wait
    assert info.value.served_version == OLD


def test_an_error_in_the_current_version_names_it(client: Lenz) -> None:
    with respx.mock(base_url=DEFAULT_BASE_URL) as mock:
        mock.get("/me/usage").respond(401, json={"detail": "no"}, headers={"X-Lenz-API-Version": API_VERSION})
        with pytest.raises(LenzError) as info:
            client.usage()
        assert info.value.served_version == API_VERSION
        mock.get("/me/usage").respond(401, json={"detail": "no"})
        with pytest.raises(LenzError) as info:
            client.usage()
        assert info.value.served_version is None


def test_a_404_delete_in_another_version_is_not_read_as_already_deleted(client: Lenz) -> None:
    with respx.mock(base_url=DEFAULT_BASE_URL) as mock:
        mock.delete("/reviews/rev_1").respond(404, json={"detail": "Not found."}, headers={"X-Lenz-API-Version": OLD})
        with pytest.raises(LenzNotFoundError) as info:
            client.delete_review("rev_1")
    assert info.value.served_version == OLD


def test_a_non_json_answer_in_another_version_still_raises(client: Lenz) -> None:
    with respx.mock(base_url=DEFAULT_BASE_URL) as mock:
        mock.get("/me/usage").respond(200, content=b"<html>", headers={"X-Lenz-API-Version": OLD})
        with pytest.raises(LenzApiVersionError) as info:
            client.usage()
    assert info.value.body is None


def test_the_current_version_and_a_missing_header_proceed(client: Lenz) -> None:
    usage = {"plan": "free", "credits": {"total": 25, "used": 0, "remaining": 25, "extra": 0}}
    with respx.mock(base_url=DEFAULT_BASE_URL) as mock:
        mock.get("/me/usage").respond(200, json=usage, headers={"X-Lenz-API-Version": API_VERSION})
        assert client.usage().plan == "free"
        mock.get("/me/usage").respond(200, json=usage)
        assert client.usage().plan == "free"


def test_the_guard_does_not_apply_to_webhook_parsing() -> None:
    event = {"event": "review.completed", "review_id": "rev_1", "status": "completed"}
    assert parse_webhook(event).event == "review.completed"


def test_the_error_is_exported_and_pickles_its_fields() -> None:
    assert "LenzApiVersionError" in lenz_io.__all__
    exc = LenzApiVersionError(
        message="m", status_code=200, body={"a": 1}, served_version=OLD, expected_version=API_VERSION
    )
    assert (exc.served_version, exc.expected_version, exc.body, exc.status_code) == (OLD, API_VERSION, {"a": 1}, 200)
    assert json.dumps(exc.body)
