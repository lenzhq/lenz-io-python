"""The wait helpers (``review_and_wait``, ``wait_for_review``, ``check_and_wait``)
stop immediately on permanent errors (401, 403, 404, 410, version mismatch),
retry transient poll failures, and bound every poll by the remaining deadline.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx
from conftest import AnyClient, make_client, make_http

from lenz_io import (
    Lenz,
    LenzApiVersionError,
    LenzAuthError,
    LenzNotFoundError,
    LenzTimeoutError,
)

pytestmark = pytest.mark.usefixtures("any_client")

BASE = "https://lenz.io/api/v1"
_CHK_RUN = {"check_id": "chk_1", "verifier": "fact", "status": "running", "poll_after_seconds": 5, "findings": []}
_CHK_DONE = {"check_id": "chk_1", "verifier": "fact", "status": "completed", "result": "clean", "findings": []}
_REV_RUN = {"review_id": "r1", "status": "running", "poll_after_seconds": 10, "findings": []}
_REV_DONE = {"review_id": "r1", "status": "completed", "result": "clean", "findings": []}


@pytest.fixture()
def client() -> Iterator[Any]:
    with make_client(api_key="lenz_test_abc123") as c:
        yield c


@pytest.fixture()
def slept(any_client: AnyClient) -> list[float]:
    return any_client.slept


@pytest.fixture()
def clock(any_client: AnyClient) -> list[float]:
    return any_client.install_clock([0.0])


def _read_timeouts(route: respx.Route) -> list[float | None]:
    return [c.request.extensions["timeout"]["read"] for c in route.calls]


@pytest.mark.parametrize(
    ("status", "body", "cls"),
    [
        (401, {"detail": "Invalid API key."}, LenzAuthError),
        (403, {"detail": "Forbidden."}, LenzAuthError),
        (404, {"detail": "Not found."}, LenzNotFoundError),
    ],
)
def test_permanent_errors_stop_review_and_check_waits(
    client: Lenz, slept: list[float], status: int, body: dict[str, Any], cls: type[Exception]
) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(202, json={"review_id": "r1", "status": "queued"})
        p_rev = r.get("/reviews/r1").respond(status, json=body)
        with pytest.raises(cls):
            client.review_and_wait("Draft.", timeout=300)
    assert p_rev.call_count == 1 and slept == []

    with respx.mock(base_url=BASE) as r:
        r.post("/check").respond(202, json={"check_id": "chk_1", "status": "queued"})
        p_chk = r.get("/checks/chk_1").respond(status, json=body)
        with pytest.raises(cls):
            client.check_and_wait("A.", timeout=300)
    assert p_chk.call_count == 1 and slept == []


def test_version_mismatch_stops_wait_at_once(client: Lenz, slept: list[float]) -> None:
    with respx.mock(base_url=BASE) as r:
        poll = r.get("/reviews/r1").respond(200, json=_REV_DONE, headers={"X-Lenz-API-Version": "2026-10-11"})
        with pytest.raises(LenzApiVersionError):
            client.wait_for_review("r1", timeout=300)
    assert poll.call_count == 1


@pytest.mark.parametrize(
    "body",
    [
        {"detail": "Internal failure.", "code": "internal"},
        {"detail": "Non-retryable server error.", "retryable": False},
    ],
)
def test_non_retryable_5xx_stops_wait_at_once(client: Lenz, slept: list[float], body: dict[str, Any]) -> None:
    from lenz_io import LenzAPIError

    with respx.mock(base_url=BASE) as r:
        poll = r.get("/reviews/r1").respond(500, json=body)
        with pytest.raises(LenzAPIError) as ei:
            client.wait_for_review("r1", timeout=300)
    assert poll.call_count == 1
    assert slept == []
    assert ei.value.retryable is False


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(500, json={"detail": "boom"}),
        httpx.Response(502, text="bad gateway"),
        httpx.Response(503, json={"detail": "unavailable"}),
        httpx.Response(429, json={"detail": "slow down"}),
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
    ],
)
def test_transient_errors_are_retried_on_next_poll(client: Lenz, slept: list[float], failure: Any) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/check").respond(202, json={"check_id": "chk_1", "status": "queued"})
        poll = r.get("/checks/chk_1")
        poll.side_effect = [failure, httpx.Response(200, json=_CHK_DONE)]
        out = client.check_and_wait("A.", timeout=300)
    assert out.status == "completed" and poll.call_count == 2


def test_stated_wait_paces_next_poll_and_no_poll_past_deadline(clock: list[float]) -> None:
    with make_client(api_key="lenz_test", timeout=30.0) as client, respx.mock(base_url=BASE) as r:
        r.post("/review").respond(202, json={"review_id": "r1", "status": "queued"})
        poll = r.get("/reviews/r1").respond(200, json=_REV_RUN)
        with pytest.raises(LenzTimeoutError):
            client.review_and_wait("Draft.", timeout=12)
    assert _read_timeouts(poll) == [12.0, 2.0]
    assert clock[0] == 12.0


def test_zero_timeout_polls_once_and_respects_timeout_phases(clock: list[float]) -> None:
    configured = httpx.Timeout(30.0, connect=1.0, pool=0.25, write=2.0)
    with make_client(api_key="lenz_test", timeout=configured) as client, respx.mock(base_url=BASE) as r:
        poll = r.get("/reviews/r1").respond(200, json=_REV_RUN)
        with pytest.raises(LenzTimeoutError):
            client.wait_for_review("r1", timeout=0)
    assert poll.call_count == 1
    assert poll.calls.last.request.extensions["timeout"] == {"connect": 1.0, "read": 30.0, "write": 2.0, "pool": 0.25}


def test_injected_http_client_timeout_and_unbounded(slept: list[float]) -> None:
    with make_http(timeout=9.0) as http, make_client(api_key="lenz_test", http_client=http) as client:
        with respx.mock(base_url=BASE) as r:
            poll = r.get("/reviews/r1").respond(200, json=_REV_DONE)
            client.wait_for_review("r1", timeout=300)
    assert _read_timeouts(poll) == [9.0]

    with make_http(timeout=None) as http2, make_client(api_key="lenz_test", http_client=http2) as client2:
        with respx.mock(base_url=BASE) as r:
            poll2 = r.get("/reviews/r1").respond(200, json=_REV_DONE)
            client2.wait_for_review("r1", timeout=300)
    assert _read_timeouts(poll2) == [pytest.approx(300.0, abs=1.0)]
