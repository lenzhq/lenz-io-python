"""Stopping a run: ``cancel_review`` and ``cancel_check``."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx
from conftest import AnyClient, make_client

from lenz_io import (
    Check,
    Lenz,
    LenzAPIError,
    LenzApiVersionError,
    LenzAuthError,
    LenzNotFoundError,
    ReviewFull,
)

pytestmark = pytest.mark.usefixtures("any_client")


@pytest.fixture()
def client() -> Iterator[Any]:
    with make_client(api_key="lenz_test_abc123") as c:
        yield c


@pytest.fixture()
def unauth_client() -> Iterator[Any]:
    with make_client() as c:
        yield c


@pytest.fixture()
def slept(any_client: AnyClient) -> list[float]:
    return any_client.slept


BASE = "https://lenz.io/api/v1"
REVIEW = "d6b2bd72"
CHECK = "chk_12bbbf65"

_CANCELLED_REVIEW = {
    "review_id": REVIEW,
    "status": "cancelled",
    "result": "incomplete",
    "created_at": "2027-02-01T10:00:00Z",
    "completed_at": "2027-02-01T10:01:00Z",
    "language": "en",
    "credits": {"charged": 2},
    "findings": [],
    "warnings": [],
}

_COMPLETED_REVIEW = {**_CANCELLED_REVIEW, "status": "completed", "result": "clean"}

_CANCELLED_CHECK = {
    "check_id": CHECK,
    "verifier": "fact",
    "status": "cancelled",
    "result": "incomplete",
    "created_at": "2027-02-01T10:00:00Z",
    "completed_at": "2027-02-01T10:00:15Z",
    "language": "en",
    "credits": {"charged": 0},
    "findings": [],
    "warnings": [],
}


class TestCancelReview:
    def test_a_review_it_stopped_is_review_full(self, client: Lenz) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post(f"/reviews/{REVIEW}/cancel").respond(200, json=_CANCELLED_REVIEW)
            review = client.cancel_review(REVIEW)
        assert isinstance(review, ReviewFull)
        assert (review.review_id, review.status, review.result) == (REVIEW, "cancelled", "incomplete")
        assert review.credits.charged == 2
        assert route.call_count == 1

    def test_it_is_the_model_get_review_returns(self, client: Lenz) -> None:
        with respx.mock(base_url=BASE) as r:
            r.post(f"/reviews/{REVIEW}/cancel").respond(200, json=_CANCELLED_REVIEW)
            r.get(f"/reviews/{REVIEW}").respond(200, json=_CANCELLED_REVIEW)
            cancelled = client.cancel_review(REVIEW)
            read = client.get_review(REVIEW)
        assert type(cancelled) is type(read)
        assert cancelled.model_dump() == read.model_dump()

    def test_a_review_that_ended_is_returned_as_it_stands(self, client: Lenz) -> None:
        with respx.mock(base_url=BASE) as r:
            r.post(f"/reviews/{REVIEW}/cancel").respond(200, json=_COMPLETED_REVIEW)
            assert client.cancel_review(REVIEW).status == "completed"

    def test_the_request_is_a_bare_post_with_no_key(self, client: Lenz) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post(f"/reviews/{REVIEW}/cancel").respond(200, json=_CANCELLED_REVIEW)
            client.cancel_review(REVIEW)
        request = route.calls.last.request
        assert request.method == "POST"
        assert request.content == b""
        assert "Idempotency-Key" not in request.headers
        assert request.headers["X-Lenz-API-Version"] == "2027-02-01"

    @pytest.mark.parametrize("review_id", ["", None])
    def test_an_empty_id_sends_nothing(self, client: Lenz, review_id: Any) -> None:
        with respx.mock(base_url=BASE, assert_all_called=False) as r:
            route = r.post(url__regex=r".*").respond(200, json={})
            with pytest.raises(ValueError, match="cancel_review"):
                client.cancel_review(review_id)
        assert route.call_count == 0

    def test_an_unknown_review_is_not_found(self, client: Lenz, slept: list[float]) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post(f"/reviews/{REVIEW}/cancel").respond(
                404, json={"detail": "Review not found.", "code": "not_found"}
            )
            with pytest.raises(LenzNotFoundError) as ei:
                client.cancel_review(REVIEW)
        assert (ei.value.status_code, ei.value.code) == (404, "not_found")
        assert route.call_count == 1 and slept == []

    def test_a_server_error_is_retried(self, client: Lenz, slept: list[float]) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post(f"/reviews/{REVIEW}/cancel")
            route.side_effect = [
                httpx.Response(503, json={"detail": "down"}),
                httpx.Response(200, json=_CANCELLED_REVIEW),
            ]
            assert client.cancel_review(REVIEW).status == "cancelled"
        assert route.call_count == 2

    def test_an_answer_in_another_version_is_refused(self, client: Lenz) -> None:
        with respx.mock(base_url=BASE) as r:
            r.post(f"/reviews/{REVIEW}/cancel").respond(
                200, json=_CANCELLED_REVIEW, headers={"X-Lenz-API-Version": "2026-10-11"}
            )
            with pytest.raises(LenzApiVersionError):
                client.cancel_review(REVIEW)

    def test_it_needs_a_key(self, unauth_client: Lenz) -> None:
        with pytest.raises(LenzAuthError):
            unauth_client.cancel_review(REVIEW)


class TestCancelCheck:
    def test_cancel_check_returns_check(self, client: Lenz) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post(f"/checks/{CHECK}/cancel").respond(200, json=_CANCELLED_CHECK)
            chk = client.cancel_check(CHECK)
        assert isinstance(chk, Check)
        assert (chk.check_id, chk.status, chk.result) == (CHECK, "cancelled", "incomplete")
        assert route.call_count == 1

    @pytest.mark.parametrize("check_id", ["", None])
    def test_empty_check_id_sends_nothing(self, client: Lenz, check_id: Any) -> None:
        with pytest.raises(ValueError, match="cancel_check"):
            client.cancel_check(check_id)

    def test_unexpected_check_cancel_body_raises(self, client: Lenz) -> None:
        with respx.mock(base_url=BASE) as r:
            r.post(f"/checks/{CHECK}/cancel").respond(200, json={"check_id": "other", "status": "cancelled"})
            with pytest.raises(LenzAPIError):
                client.cancel_check(CHECK)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"review_id": REVIEW},
        {"status": "cancelled"},
        [],
        {"review_id": "other", "status": "cancelled", "findings": []},
    ],
)
def test_a_review_cancel_answer_that_is_not_the_review_is_an_error(client: Lenz, body: Any) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post(f"/reviews/{REVIEW}/cancel").respond(200, json=body)
        with pytest.raises(LenzAPIError):
            client.cancel_review(REVIEW)


@pytest.mark.parametrize(
    ("status", "code"), [(401, "not_authenticated"), (404, "not_found"), (422, "validation_error")]
)
def test_cancel_error_keeps_server_code(status: int, code: str) -> None:
    from lenz_io.errors import map_response_to_error

    err = map_response_to_error(status, json.dumps({"detail": "x", "code": code}).encode(), {})
    assert err.code == code
