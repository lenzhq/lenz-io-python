"""Connector-oriented safeguards on both clients: error headers, non-object
JSON, unsendable keys, blank inputs, idempotency=False, ``raw`` deep copies,
Content-Type omission on bodyless requests, and ``_stated_retry_after``.
"""

from __future__ import annotations

import json
import pickle
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from conftest import make_client

from lenz_io import (
    LenzAPIError,
    LenzAuthError,
    LenzConnectionError,
    LenzError,
    LenzInvalidResponseError,
    LenzUsageError,
    ReviewStarted,
)
from lenz_io._core import DEFAULT_TIMEOUT, _stated_retry_after
from lenz_io.errors import ResponseHeaders
from lenz_io.webhooks import parse_webhook

pytestmark = pytest.mark.usefixtures("any_client")

BASE = "https://lenz.io/api/v1"
KEY = "lenz_test_abc123"
_USAGE = {"plan": "free", "credits": {"total": 100, "used": 40, "remaining": 60, "extra": 5}, "costs": {"check": 1}}


@pytest.fixture()
def client() -> Iterator[Any]:
    with make_client(api_key=KEY, max_retries=0) as c:
        yield c


def test_error_carries_case_insensitive_headers_and_code(client: Any) -> None:
    with respx.mock(base_url=BASE) as r:
        r.get("/me/usage").respond(
            429, json={"detail": "slow", "code": "rate_limited"}, headers={"Retry-After": "90", "X-Request-ID": "rq1"}
        )
        with pytest.raises(LenzError) as ei:
            client.usage()
    assert ei.value.code == "rate_limited"
    assert ei.value.headers["retry-after"] == ei.value.headers["Retry-After"] == "90"
    assert ei.value.retry_after == 90  # type: ignore[attr-defined]
    assert pickle.loads(pickle.dumps(ei.value.headers))["retry-after"] == "90"
    with pytest.raises(TypeError):
        ei.value.headers["X-New"] = "1"  # type: ignore[index]


@pytest.mark.parametrize("content", [b"null", b"[]", b"[1, 2]", b"42", b'"x"', b"true"])
def test_json_non_object_is_invalid_response(client: Any, content: bytes) -> None:
    with respx.mock(base_url=BASE) as r:
        r.get("/me/usage").respond(200, content=content, headers={"X-Request-ID": "rq9"})
        with pytest.raises(LenzInvalidResponseError) as ei:
            client.usage()
    assert (ei.value.status_code, ei.value.body, ei.value.request_id) == (200, None, "rq9")
    assert "not an object" in ei.value.message
    assert isinstance(ei.value, (json.JSONDecodeError, LenzAPIError))


_BAD_KEYS = ["lenz_a bc", "lenz_ab\tc", "lenz_\x00abc", "lenz_abcé", "lenz_a\u2028bc", "lenz_a\nbc", "\u00a0lenz_abc"]


@pytest.mark.parametrize("key", _BAD_KEYS)
def test_bad_key_refused_in_constructor_and_with_options(client: Any, key: str) -> None:
    with pytest.raises(LenzAuthError):
        make_client(api_key=key)
    with pytest.raises(LenzAuthError):
        client.with_options(api_key=key)


def test_bad_key_in_env_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LENZ_API_KEY", "lenz_a bc")
    with pytest.raises(LenzAuthError) as ei:
        make_client()
    assert "LENZ_API_KEY" in str(ei.value)


def test_job_submit_idempotency_flag(client: Any) -> None:
    with respx.mock(base_url=BASE) as r:
        route = r.post("/review").respond(202, json={"review_id": "r1", "status": "queued"})
        client.review("Draft.")
        client.review("Draft.", idempotency_key="pinned")
        client.review("Draft.", idempotency=False)
        client.review("Draft.", idempotency_key="")
    keys = [c.request.headers.get("Idempotency-Key") for c in route.calls]
    assert len(keys[0] or "") == 32
    assert keys[1:] == ["pinned", None, None]


def test_review_and_wait_passes_idempotency_false_on(client: Any) -> None:
    done = json.loads((Path(__file__).parent / "fixtures/contract/review_completed.json").read_text(encoding="utf-8"))
    with respx.mock(base_url=BASE) as r:
        submit = r.post("/review").respond(202, json={"review_id": done["review_id"], "status": "queued"})
        r.get(f"/reviews/{done['review_id']}").respond(200, json=done)
        client.review_and_wait("Draft.", idempotency=False)
    assert "Idempotency-Key" not in submit.calls.last.request.headers


def test_raw_is_deep_copy_of_received_body(client: Any) -> None:
    body = {
        "check_id": "chk_1",
        "verifier": "fact",
        "status": "completed",
        "findings": [{"index": 0, "verifier": "fact", "statement": "A.", "verdict": "Supported", "future": [1]}],
    }
    with respx.mock(base_url=BASE) as r:
        r.post("/check").respond(200, json=body)
        out = client.check("A.")
    assert out.raw == body
    assert out.findings[0].raw == body["findings"][0]
    copy = out.raw
    assert copy is not None
    copy["findings"][0]["statement"] = "B."
    assert out.raw == body
    assert ReviewStarted(review_id="r1", status="queued").raw is None


def test_content_type_sent_only_with_body(client: Any) -> None:
    with respx.mock(base_url=BASE) as r:
        get = r.get("/me/usage").respond(200, json=_USAGE)
        cancel = r.post("/reviews/r1/cancel").respond(
            200, json={"review_id": "r1", "status": "cancelled", "findings": []}
        )
        post = r.post("/check").respond(200, json={"check_id": "c1", "status": "completed", "findings": []})
        client.usage()
        client.cancel_review("r1")
        client.check("A.")
    assert "content-type" not in get.calls.last.request.headers
    assert "content-type" not in cancel.calls.last.request.headers
    assert post.calls.last.request.headers["content-type"] == "application/json"


def test_wait_on_unsendable_base_url_raises_connection_error() -> None:
    with make_client(api_key=KEY, base_url="ftp://lenz.io/api/v1") as c:
        with pytest.raises(LenzConnectionError):
            c.wait_for_review("r1", timeout=60)


def test_stated_retry_after_and_webhook_usage_error() -> None:
    assert (
        _stated_retry_after(
            httpx.Response(503, json={"code": "capacity", "retry_after": 30}, headers={"Retry-After": "5"})
        )
        == 30
    )
    assert _stated_retry_after(httpx.Response(503, json={"code": "capacity"}, headers={"Retry-After": "5"})) == 5
    assert (
        _stated_retry_after(httpx.Response(503, json={"detail": "x", "retry_after": 30}, headers={"Retry-After": "5"}))
        == 5
    )
    with pytest.raises(LenzUsageError):
        parse_webhook(b"[1]")


@pytest.mark.sync_only
def test_explicit_default_timeout_counts_with_borrowed_client() -> None:
    from lenz_io import Lenz

    with respx.mock(base_url=BASE) as r:
        route = r.get("/me/usage").respond(200, json=_USAGE)
        borrowed = httpx.Client(timeout=300.0)
        Lenz(api_key=KEY, http_client=borrowed, timeout=DEFAULT_TIMEOUT).usage()
        Lenz(api_key=KEY, http_client=borrowed).usage()
    assert [c.request.extensions["timeout"]["read"] for c in route.calls] == [30.0, 300.0]
    assert dict(ResponseHeaders()) == {}
