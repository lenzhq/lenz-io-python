"""Idempotent resend on 409 ``idempotency_conflict`` and ``exc.idempotency_key``
preservation across canonical 2027-02-01 endpoints on both sync and async clients.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx
from conftest import AnyClient, make_client
from pydantic import ValidationError

from lenz_io import (
    CheckFailed,
    CheckTimeout,
    Lenz,
    LenzConnectionError,
    LenzError,
    LenzInvalidResponseError,
    LenzRequestTimeoutError,
    LenzValidationError,
    ReviewFailed,
)

pytestmark = pytest.mark.usefixtures("any_client")

BASE = "https://lenz.io/api/v1"
_CONFLICT = {"detail": "A request with this Idempotency-Key is still being processed.", "code": "idempotency_conflict"}
_CHECK_DONE = {"check_id": "chk_1", "verifier": "fact", "status": "completed", "result": "clean", "findings": []}
_EXTRACT_DONE = {"status": "ready", "statements": [{"statement": "A."}]}


@pytest.fixture()
def client() -> Iterator[Any]:
    with make_client(api_key="lenz_test_abc123") as c:
        yield c


@pytest.fixture()
def slept(any_client: AnyClient) -> list[float]:
    return any_client.slept


def _keys(route: respx.Route) -> list[str | None]:
    return [c.request.headers.get("Idempotency-Key") for c in route.calls]


def _bodies(route: respx.Route) -> list[bytes]:
    return [c.request.content for c in route.calls]


_CALLS = [
    ("/check", _CHECK_DONE, lambda c, **kw: c.check("A.", **kw)),
    ("/extract", _EXTRACT_DONE, lambda c, **kw: c.extract(text="A.", **kw)),
]


@pytest.mark.parametrize(("path", "ok", "call"), _CALLS)
class TestConflictResend:
    def test_then_succeeds_with_same_key_and_body(
        self, client: Lenz, slept: list[float], path: str, ok: dict[str, Any], call: Any
    ) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post(path)
            route.side_effect = [httpx.Response(409, json=_CONFLICT), httpx.Response(200, json=ok)]
            call(client)
        assert route.call_count == 2
        keys = _keys(route)
        assert keys[0] and keys[0] == keys[1]
        assert _bodies(route)[0] == _bodies(route)[1]
        assert slept == [1.0]

    def test_stated_wait_and_caller_key_honoured(
        self, client: Lenz, slept: list[float], path: str, ok: dict[str, Any], call: Any
    ) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post(path)
            route.side_effect = [
                httpx.Response(409, json=_CONFLICT, headers={"Retry-After": "3"}),
                httpx.Response(200, json=ok),
            ]
            call(client, idempotency_key="mine")
        assert _keys(route) == ["mine", "mine"]
        assert slept == [3.0]

    def test_still_conflicting_raises_retryable_with_key(
        self, client: Lenz, slept: list[float], path: str, ok: dict[str, Any], call: Any
    ) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post(path).respond(409, json=_CONFLICT)
            with pytest.raises(LenzError) as ei:
                call(client)
        assert route.call_count == 4
        assert len(set(_keys(route))) == 1
        assert ei.value.status_code == 409
        assert ei.value.code == "idempotency_conflict"
        assert ei.value.retryable is True
        assert ei.value.idempotency_key == _keys(route)[0]

    def test_without_key_conflict_is_not_resent(
        self, client: Lenz, slept: list[float], path: str, ok: dict[str, Any], call: Any
    ) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post(path).respond(409, json=_CONFLICT)
            with pytest.raises(LenzError) as ei:
                call(client, idempotency=False)
        assert route.call_count == 1
        assert ei.value.idempotency_key is None


def test_long_stated_wait_capped_and_other_409_not_resent(client: Lenz, slept: list[float]) -> None:
    with respx.mock(base_url=BASE) as r:
        route = r.post("/check")
        route.side_effect = [
            httpx.Response(409, json=_CONFLICT, headers={"Retry-After": "3600"}),
            httpx.Response(200, json=_CHECK_DONE),
        ]
        client.check("A.")
    assert slept == [1.0]

    with respx.mock(base_url=BASE) as r:
        r2 = r.post("/reviews/r1/continue").respond(409, json={"detail": "Running.", "code": "review_running"})
        with pytest.raises(LenzError):
            client.continue_review("r1")
    assert r2.call_count == 1


class TestReviewConflictAndErrorKeys:
    def test_conflict_naming_review_returns_at_once_else_resends(self, client: Lenz, slept: list[float]) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(409, json={**_CONFLICT, "review_id": "r1"})
            started = client.review("Draft.")
        assert started.review_id == "r1" and route.call_count == 1

        with respx.mock(base_url=BASE) as r:
            route2 = r.post("/review")
            route2.side_effect = [
                httpx.Response(409, json=_CONFLICT),
                httpx.Response(202, json={"review_id": "r1", "status": "queued"}),
            ]
            started2 = client.review("Draft.")
        assert started2.review_id == "r1" and len(set(_keys(route2))) == 1

    def test_errors_carry_idempotency_key(self, client: Lenz, slept: list[float]) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/check").respond(422, json={"detail": "Bad.", "code": "validation_error"})
            with pytest.raises(LenzValidationError) as ei:
                client.check("A.")
        assert ei.value.idempotency_key == route.calls.last.request.headers["Idempotency-Key"]

        for failure, cls in (
            (httpx.ConnectError("refused"), LenzConnectionError),
            (httpx.ReadTimeout("slow"), LenzRequestTimeoutError),
            (httpx.RemoteProtocolError("cut off"), LenzConnectionError),
        ):
            with respx.mock(base_url=BASE) as r:
                r.post("/check").mock(side_effect=failure)
                with pytest.raises(cls) as ei2:
                    client.check("A.", idempotency_key="k-conn")
            assert ei2.value.idempotency_key == "k-conn"

    def test_wait_errors_preserve_submit_idempotency_key(self, client: Lenz, slept: list[float]) -> None:
        with respx.mock(base_url=BASE) as r:
            submit = r.post("/review").respond(202, json={"review_id": "r1", "status": "queued"})
            r.get("/reviews/r1").respond(
                200, json={"review_id": "r1", "status": "failed", "findings": [], "failure": {"code": "internal"}}
            )
            with pytest.raises(ReviewFailed) as ei:
                client.review_and_wait("Draft.")
        assert ei.value.idempotency_key == submit.calls.last.request.headers["Idempotency-Key"]

        with respx.mock(base_url=BASE) as r:
            r.post("/check").respond(202, json={"check_id": "chk_1", "status": "queued"})
            r.get("/checks/chk_1").respond(
                200, json={"check_id": "chk_1", "status": "failed", "findings": [], "failure": {"code": "internal"}}
            )
            with pytest.raises(CheckFailed) as ei2:
                client.check_and_wait("A.", idempotency_key="k-cf")
        assert ei2.value.idempotency_key == "k-cf"

        with respx.mock(base_url=BASE) as r:
            r.post("/check").respond(202, json={"check_id": "chk_1", "status": "queued"})
            r.get("/checks/chk_1").respond(200, json={"check_id": "chk_1", "status": "running", "findings": []})
            with pytest.raises(CheckTimeout) as ei3:
                client.check_and_wait("A.", timeout=0, idempotency_key="k-ct")
        assert ei3.value.idempotency_key == "k-ct"


@pytest.mark.parametrize(
    ("path", "body", "call"),
    [
        ("/check", {"findings": "x"}, lambda c: c.check("A.", idempotency_key="k")),
        ("/extract", {"status": ["x"]}, lambda c: c.extract(text="A.", idempotency_key="k")),
        ("/review", {"review_id": ["x"]}, lambda c: c.review("Draft.", idempotency_key="k")),
    ],
)
def test_unreadable_model_response_carries_key(client: Lenz, path: str, body: dict[str, Any], call: Any) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post(path).respond(200, json=body)
        with pytest.raises(LenzInvalidResponseError) as ei:
            call(client)
    assert ei.value.idempotency_key == "k"
    assert isinstance(ei.value.__cause__, ValidationError)
    with respx.mock(base_url=BASE) as r:
        r.post(path).respond(200, content=b"<html>not json</html>")
        with pytest.raises(json.JSONDecodeError) as ei2:
            call(client)
    assert ei2.value.idempotency_key == "k"  # type: ignore[attr-defined]
