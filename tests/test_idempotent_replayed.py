"""Tests for ``idempotent_replayed`` on sync ``Lenz`` and async ``AsyncLenz``."""

from __future__ import annotations

import pickle
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx
from conftest import make_client

from lenz_io import CheckFailed, CheckTimeout, ReviewFailed, ReviewTimeout
from lenz_io.models import Check, ExtractedClaims, ReviewFull, ReviewStarted, _meta_of

pytestmark = pytest.mark.usefixtures("any_client")

BASE = "https://lenz.io/api/v1"
KEY = "lenz_test_abc123"

_REVIEW_DONE = {
    "review_id": "rev_1",
    "status": "completed",
    "result": "clean",
    "findings": [],
}
_REVIEW_RUNNING = {
    "review_id": "rev_1",
    "status": "running",
    "poll_after_seconds": 5,
    "findings": [],
}
_REVIEW_FAILED = {
    "review_id": "rev_1",
    "status": "failed",
    "findings": [],
    "failure": {"code": "internal", "retryable": False},
}
_CHECK_QUEUED = {"check_id": "chk_1", "status": "queued", "poll_after_seconds": 5}
_CHECK_DONE = {
    "check_id": "chk_1",
    "status": "completed",
    "verifier": "fact",
    "result": "clean",
    "findings": [
        {
            "index": 0,
            "verifier": "fact",
            "status": "completed",
            "triage": "ok",
            "statement": "Water boils at 100 C.",
            "verdict": "Supported",
            "confidence": "high",
        }
    ],
}
_CHECK_FAILED = {
    "check_id": "chk_1",
    "status": "failed",
    "verifier": "fact",
    "findings": [],
    "failure": {"code": "internal", "retryable": False},
}
_EXTRACT_BODY = {
    "status": "ready",
    "statements": [{"statement": "Water boils at 100 C."}],
    "language": "en",
}


@pytest.fixture()
def client() -> Iterator[Any]:
    with make_client(api_key=KEY, max_retries=0) as c:
        yield c


@pytest.fixture()
def clock(any_client: Any) -> list[float]:
    return any_client.install_clock([0.0])  # type: ignore[no-any-return]


# ── 1. Header parsing (case-insensitive, truthy/falsy/absent) ─────────────


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"Idempotent-Replayed": "true"}, True),
        ({"idempotent-replayed": "true"}, True),
        ({"IDEMPOTENT-REPLAYED": "True"}, True),
        ({"Idempotent-Replayed": "TRUE"}, True),
        ({"Idempotent-Replayed": "  true  "}, True),
        ({}, False),
        ({"Idempotent-Replayed": "false"}, False),
        ({"Idempotent-Replayed": "False"}, False),
        ({"Idempotent-Replayed": ""}, False),
        ({"Idempotent-Replayed": "1"}, False),
    ],
)
def test_header_parsing_on_direct_post(client: Any, headers: dict[str, str], expected: bool) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/check").respond(200, json=_CHECK_DONE, headers=headers)
        res = client.check(items=["Water boils at 100 C."], verifier="fact", idempotency_key="k1")
    assert res.idempotent_replayed is expected


# ── 2. Every canonical idempotent POST endpoint ───────────────────────────


@pytest.mark.parametrize(
    ("path", "status", "body", "call"),
    [
        ("/review", 202, {"review_id": "rev_1", "status": "queued"}, lambda c: c.review("Draft.", idempotency_key="k")),
        (
            "/review/file",
            202,
            {"review_id": "rev_1", "status": "queued"},
            lambda c: c.review_file(b"%PDF-1.4\n", filename="doc.pdf", idempotency_key="k"),
        ),
        (
            "/reviews/rev_1/continue",
            202,
            {
                "review_id": "rev_1",
                "continuation": {"run_id": "run_1", "status": "queued", "progress": {"total": 1, "remaining": 1}},
                "poll_after_seconds": 3,
            },
            lambda c: c.continue_review("rev_1", idempotency_key="k"),
        ),
        ("/check", 200, _CHECK_DONE, lambda c: c.check("Water boils at 100 C.", idempotency_key="k")),
        ("/check", 202, _CHECK_QUEUED, lambda c: c.check("Water boils at 100 C.", wait=False, idempotency_key="k")),
        ("/extract", 200, _EXTRACT_BODY, lambda c: c.extract(text="Water boils at 100 C.", idempotency_key="k")),
        (
            "/extract/file",
            200,
            _EXTRACT_BODY,
            lambda c: c.extract_file(b"%PDF-1.4\n", filename="doc.pdf", idempotency_key="k"),
        ),
    ],
)
def test_all_idempotent_post_methods(client: Any, path: str, status: int, body: dict[str, Any], call: Any) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post(path).respond(status, json=body, headers={"Idempotent-Replayed": "true"})
        replayed = call(client)
    assert replayed.idempotent_replayed is True

    with respx.mock(base_url=BASE) as r:
        r.post(path).respond(status, json=body)
        fresh = call(client)
    assert fresh.idempotent_replayed is False


# ── 3. *_and_wait helpers preserve idempotent_replayed across GET polls ───


def test_review_and_wait_preserves_idempotent_replayed(client: Any, clock: list[float]) -> None:
    updates: list[ReviewFull] = []
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(
            202,
            json={"review_id": "rev_1", "status": "queued"},
            headers={"Idempotent-Replayed": "true"},
        )
        r.get("/reviews/rev_1").mock(
            side_effect=[
                respx.MockResponse(200, json=_REVIEW_RUNNING),
                respx.MockResponse(200, json=_REVIEW_DONE),
            ]
        )
        out = client.review_and_wait("Draft.", idempotency_key="k", on_update=updates.append)
    assert out.idempotent_replayed is True
    assert out.http_status == 200
    assert len(updates) == 2
    assert all(u.idempotent_replayed is True for u in updates)
    assert "idempotent_replayed" not in out.model_dump()
    assert pickle.loads(pickle.dumps(out)).idempotent_replayed is True
    assert out.model_copy(deep=True).idempotent_replayed is True


def test_review_and_wait_fresh_is_false(client: Any, clock: list[float]) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(202, json={"review_id": "rev_1", "status": "queued"})
        r.get("/reviews/rev_1").respond(200, json=_REVIEW_DONE)
        out = client.review_and_wait("Draft.", idempotency_key="k")
    assert out.idempotent_replayed is False


def test_review_file_and_wait_preserves_idempotent_replayed(client: Any, clock: list[float]) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/review/file").respond(
            202,
            json={"review_id": "rev_1", "status": "queued"},
            headers={"Idempotent-Replayed": "True"},
        )
        r.get("/reviews/rev_1").respond(200, json=_REVIEW_DONE)
        out = client.review_file_and_wait(b"%PDF-1.4\n", filename="doc.pdf", idempotency_key="k")
    assert out.idempotent_replayed is True


def test_check_and_wait_preserves_idempotent_replayed_on_202_poll(client: Any, clock: list[float]) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/check").respond(202, json=_CHECK_QUEUED, headers={"Idempotent-Replayed": "true"})
        r.get("/checks/chk_1").respond(200, json=_CHECK_DONE)
        out = client.check_and_wait("Water boils at 100 C.", idempotency_key="k")
    assert out.idempotent_replayed is True
    assert out.http_status == 200
    assert out.findings[0].idempotent_replayed is False


def test_check_and_wait_preserves_idempotent_replayed_on_sync_200(client: Any) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/check").respond(200, json=_CHECK_DONE, headers={"Idempotent-Replayed": "true"})
        out = client.check_and_wait("Water boils at 100 C.", idempotency_key="k")
    assert out.idempotent_replayed is True


def test_check_and_wait_fresh_is_false(client: Any, clock: list[float]) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/check").respond(202, json=_CHECK_QUEUED)
        r.get("/checks/chk_1").respond(200, json=_CHECK_DONE)
        out = client.check_and_wait("Water boils at 100 C.", idempotency_key="k")
    assert out.idempotent_replayed is False


def test_and_wait_timeout_preserves_idempotent_replayed_on_partial(client: Any, clock: list[float]) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(
            202,
            json={"review_id": "rev_1", "status": "queued"},
            headers={"Idempotent-Replayed": "true"},
        )
        r.get("/reviews/rev_1").respond(200, json=_REVIEW_RUNNING)
        with pytest.raises(ReviewTimeout) as ei:
            client.review_and_wait("Draft.", idempotency_key="k", timeout=0)
    assert ei.value.partial is not None
    assert ei.value.partial.idempotent_replayed is True

    with respx.mock(base_url=BASE) as r:
        r.post("/check").respond(202, json=_CHECK_QUEUED, headers={"Idempotent-Replayed": "true"})
        r.get("/checks/chk_1").respond(200, json=_CHECK_QUEUED)
        with pytest.raises(CheckTimeout) as ei2:
            client.check_and_wait("Water.", idempotency_key="k", timeout=0)
    assert ei2.value.partial is not None
    assert ei2.value.partial.idempotent_replayed is True


def test_sdk_retry_receiving_replay_sets_idempotent_replayed(clock: list[float]) -> None:
    with make_client(api_key=KEY, max_retries=1) as retry_client, respx.mock(base_url=BASE) as r:
        r.post("/check").mock(
            side_effect=[
                httpx.ReadTimeout("timeout"),
                respx.MockResponse(200, json=_CHECK_DONE, headers={"Idempotent-Replayed": "true"}),
            ]
        )
        res = retry_client.check("Water boils at 100 C.")
    assert res.idempotent_replayed is True


def test_409_settled_by_conflict_has_idempotent_replayed_false(client: Any) -> None:
    conflict = {"detail": "in flight", "code": "idempotency_conflict", "review_id": "rev_9"}
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(409, json=conflict)
        started = client.review("Draft.", idempotency_key="k")
    assert started.settled_by_conflict is True
    assert started.idempotent_replayed is False


def test_meta_pickle_reduce_stays_three_args_for_direct_responses(client: Any, clock: list[float]) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/check").respond(200, json=_CHECK_DONE, headers={"Idempotent-Replayed": "true"})
        direct = client.check("Water boils at 100 C.", idempotency_key="k")
    direct_meta = _meta_of(direct)
    assert direct_meta is not None
    assert len(direct_meta.__reduce__()[1]) == 3

    with respx.mock(base_url=BASE) as r:
        r.post("/check").respond(202, json=_CHECK_QUEUED, headers={"Idempotent-Replayed": "true"})
        r.get("/checks/chk_1").respond(200, json=_CHECK_DONE)
        waited = client.check_and_wait("Water boils at 100 C.", idempotency_key="k2")
    waited_meta = _meta_of(waited)
    assert waited_meta is not None
    assert len(waited_meta.__reduce__()[1]) == 4
    assert pickle.loads(pickle.dumps(waited)).idempotent_replayed is True


def test_and_wait_failure_preserves_idempotent_replayed_on_error_payload(client: Any, clock: list[float]) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(
            202,
            json={"review_id": "rev_1", "status": "queued"},
            headers={"Idempotent-Replayed": "true"},
        )
        r.get("/reviews/rev_1").respond(200, json=_REVIEW_FAILED)
        with pytest.raises(ReviewFailed) as ei:
            client.review_and_wait("Draft.", idempotency_key="k")
    assert ei.value.review is not None
    assert ei.value.review.idempotent_replayed is True

    with respx.mock(base_url=BASE) as r:
        r.post("/check").respond(202, json=_CHECK_QUEUED, headers={"Idempotent-Replayed": "true"})
        r.get("/checks/chk_1").respond(200, json=_CHECK_FAILED)
        with pytest.raises(CheckFailed) as ei2:
            client.check_and_wait("Water.", idempotency_key="k")
    assert ei2.value.check is not None
    assert ei2.value.check.idempotent_replayed is True


# ── 4. Metadata invariants ────────────────────────────────────────────────


def test_metadata_invariants(client: Any) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/extract").respond(200, json=_EXTRACT_BODY, headers={"Idempotent-Replayed": "true"})
        replayed = client.extract(text="Water boils at 100 C.", idempotency_key="k")
    with respx.mock(base_url=BASE) as r:
        r.post("/extract").respond(200, json=_EXTRACT_BODY)
        fresh = client.extract(text="Water boils at 100 C.", idempotency_key="k2")

    assert replayed.idempotent_replayed is True
    assert fresh.idempotent_replayed is False
    assert replayed.statements[0].idempotent_replayed is False
    assert "idempotent_replayed" not in replayed.model_dump()
    assert replayed == fresh
    assert pickle.loads(pickle.dumps(replayed)).idempotent_replayed is True
    assert replayed.model_copy(deep=True).idempotent_replayed is True
    assert ReviewStarted(review_id="r").idempotent_replayed is False
    assert Check(check_id="c").idempotent_replayed is False
    assert ExtractedClaims.model_validate(_EXTRACT_BODY).idempotent_replayed is False


def test_get_endpoints_and_wait_for_review_default_to_false(client: Any, clock: list[float]) -> None:
    with respx.mock(base_url=BASE) as r:
        r.get("/reviews/rev_1").respond(200, json=_REVIEW_DONE)
        r.get("/checks/chk_1").respond(200, json=_CHECK_DONE)
        r.get("/me/usage").respond(200, json={"plan": "pro"})
        assert client.get_review("rev_1").idempotent_replayed is False
        assert client.wait_for_review("rev_1").idempotent_replayed is False
        assert client.get_check("chk_1").idempotent_replayed is False
        assert client.usage().idempotent_replayed is False
