"""Edge inputs: empty webhook secret, socket timeout cap, infinite/huge Retry-After."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import respx
from conftest import AnyClient

from lenz_io import Check, LenzRateLimitError, LenzWebhookSignatureError, ReviewFull, verify_signature
from lenz_io._core import DEFAULT_BASE_URL
from lenz_io.errors import map_response_to_error
from lenz_io.webhooks import _sign

KEY = "lenz_" + "0" * 32


@pytest.mark.parametrize("secret", ["", None])
def test_verify_signature_refuses_empty_secret(secret: Any) -> None:
    body = b'{"event": "review.completed"}'
    with pytest.raises(ValueError, match="non-empty secret"):
        verify_signature(body, _sign(body, ""), secret)


def test_real_secret_verifies() -> None:
    body = b"{}"
    assert verify_signature(body, _sign(body, "s3cret"), "s3cret") is True
    with pytest.raises(LenzWebhookSignatureError):
        verify_signature(body, _sign(body, "other"), "s3cret")


_TOO_LONG = [1e10, 2_147_484, (5, 1e10, 5, 5)]


@pytest.mark.parametrize("bad", _TOO_LONG)
def test_timeout_past_limit_refused_everywhere(bad: Any, any_client: AnyClient) -> None:
    make = any_client.make
    for call in (
        lambda: make(api_key=KEY, timeout=bad),
        lambda: make(api_key=KEY).with_options(timeout=bad),
        lambda: make(api_key=KEY).usage(timeout=bad),
        lambda: make(api_key=KEY).extract(text="Doc.", timeout=bad),
    ):
        with pytest.raises(ValueError, match="2,147,483"):
            call()


def test_httpx_timeout_limit(any_client: AnyClient) -> None:
    with pytest.raises(ValueError, match="2,147,483"):
        any_client.make(api_key=KEY, timeout=httpx.Timeout(5, read=1e10))
    any_client.make(api_key=KEY, timeout=2_147_483).with_options(timeout=(1, 2_147_483, None, 1)).close()


@pytest.mark.parametrize("header", ["1e999", "inf", "-inf", "-1e999", "nan"])
def test_non_finite_retry_after_falls_back_to_backoff(header: str, any_client: AnyClient) -> None:
    slept = any_client.slept
    with respx.mock(base_url=DEFAULT_BASE_URL) as r:
        route = r.get("/me/usage").respond(
            429, json={"code": "rate_limited", "detail": "slow"}, headers={"Retry-After": header}
        )
        with pytest.raises(LenzRateLimitError):
            any_client.make(api_key=KEY).usage()
    assert route.call_count == 4
    assert slept == [1.0, 2.0, 4.0]


def test_huge_finite_retry_after_raises_at_once(any_client: AnyClient) -> None:
    with respx.mock(base_url=DEFAULT_BASE_URL) as r:
        route = r.get("/me/usage").respond(
            429, json={"code": "rate_limited", "detail": "slow"}, headers={"Retry-After": "1e300"}
        )
        with pytest.raises(LenzRateLimitError):
            any_client.make(api_key=KEY).usage()
    assert route.call_count == 1


def test_cancelled_review_and_check_keep_null_failure() -> None:
    review = ReviewFull.model_validate({"review_id": "r1", "status": "cancelled", "findings": []})
    check = Check.model_validate({"check_id": "c1", "status": "cancelled", "findings": []})
    assert review.failure is None and check.failure is None


@pytest.mark.parametrize(
    ("status", "body", "header", "expected"),
    [
        (503, {"detail": "busy"}, "1e300", 2_147_483),
        (503, {"detail": "busy"}, "inf", None),
        (503, {"detail": "busy"}, "nan", None),
        (503, {"detail": "busy"}, "30", 30),
        (503, {"code": "capacity", "detail": "busy", "retry_after": 1e300}, None, 2_147_483),
        (503, {"code": "capacity", "detail": "busy", "retry_after": "inf"}, "45", 45),
        (429, {"code": "rate_limited", "detail": "slow"}, "1e300", 2_147_483),
        (429, {"code": "rate_limited", "detail": "slow", "reset_in_seconds": 7}, "inf", 7),
        (429, {"code": "rate_limited", "detail": "slow"}, "inf", 0),
    ],
)
def test_public_retry_after(status: int, body: dict[str, Any], header: str | None, expected: Any) -> None:
    headers = {"Retry-After": header} if header is not None else {}
    err = map_response_to_error(status, json.dumps(body).encode(), headers)
    assert err.retry_after == expected  # type: ignore[attr-defined]
