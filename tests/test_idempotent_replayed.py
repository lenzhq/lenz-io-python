"""Tests for ``idempotent_replayed`` on sync ``Lenz`` and async ``AsyncLenz``."""

from __future__ import annotations

import pickle
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx
from conftest import make_client

from lenz_io import CheckFailed, CheckTimeout, Lenz, ReviewFailed, ReviewTimeout
from lenz_io.models import AssessResponse, Check, ReviewFull, ReviewStarted, _meta_of

pytestmark = pytest.mark.usefixtures("any_client")

BASE = "https://lenz.io/api/v1"
KEY = "lenz_test_abc123"

_REVIEW_DONE = {
    "review_id": "rev_1",
    "status": "completed",
    "findings": [],
    "issues": [],
    "failures": [],
    "claims": [],
}
_REVIEW_RUNNING = {
    "review_id": "rev_1",
    "status": "running",
    "poll_after_seconds": 5,
    "findings": [],
    "issues": [],
    "failures": [],
    "claims": [],
}
_REVIEW_FAILED = {
    "review_id": "rev_1",
    "status": "failed",
    "findings": [],
    "issues": [],
    "failures": [],
    "claims": [],
    "failure": {"code": "internal", "failure_reason": "internal", "retryable": False},
}
_CHECK_QUEUED = {"check_id": "chk_1", "status": "queued", "poll_after_seconds": 5}
_CHECK_DONE = {
    "check_id": "chk_1",
    "status": "completed",
    "verifier": "fact",
    "findings": [
        {
            "verifier": "fact",
            "statement": "Water boils at 100 C.",
            "verdict": "True",
            "confidence": "high",
        }
    ],
}
_CHECK_FAILED = {
    "check_id": "chk_1",
    "status": "failed",
    "verifier": "fact",
    "findings": [],
    "failure": {"code": "internal", "failure_reason": "internal", "retryable": False},
}
_CITECHECK_DONE = {
    "citecheck_id": "cc_1",
    "status": "completed",
    "citations": [],
    "citation_issues": [],
    "citation_failures": [],
}
_ASSESS_BODY = {
    "claims": [{"claim": "Water boils at 100 C.", "verdict": "True", "confidence": "high"}],
    "more_claims": [],
}
_EXTRACT_BODY = {
    "status": "ok",
    "claims": ["Water boils at 100 C."],
    "statements": [{"statement": "Water boils at 100 C."}],
}
_VERIFY_DONE_STATUS = {
    "task_id": "t_1",
    "status": "completed",
    "result": {"verification_id": "v_1", "claim": "Water boils at 100 C.", "verdict": "True", "confidence": "high"},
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


# ── 2. Every idempotent POST endpoint ─────────────────────────────────────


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
        ("/check", 200, _CHECK_DONE, lambda c: c.check("Water boils at 100 C.", idempotency_key="k")),
        ("/check", 202, _CHECK_QUEUED, lambda c: c.check("Water boils at 100 C.", wait=False, idempotency_key="k")),
        ("/extract", 200, _EXTRACT_BODY, lambda c: c.extract(text="Water boils at 100 C.", idempotency_key="k")),
        (
            "/extract/file",
            200,
            _EXTRACT_BODY,
            lambda c: c.extract_file(b"%PDF-1.4\n", filename="doc.pdf", idempotency_key="k"),
        ),
        ("/verify", 202, {"task_id": "t_1", "status": "processing"}, lambda c: c.verify("Water.", idempotency_key="k")),
        (
            "/verify/batch",
            202,
            {"batch_id": "b_1", "items": [{"task_id": "t_1", "claim": "Water."}]},
            lambda c: c.verify_batch(claims=[{"claim": "Water."}], idempotency_key="k"),
        ),
        (
            "/verify/t_0/select",
            202,
            {"batch_id": "b_1", "items": [{"task_id": "t_1", "claim": "Water."}]},
            lambda c: c.select("t_0", claims=["Water."], idempotency_key="k"),
        ),
        ("/assess", 200, _ASSESS_BODY, lambda c: c.assess("Water boils at 100 C.", idempotency_key="k")),
        (
            "/citecheck",
            202,
            {"citecheck_id": "cc_1", "status": "queued"},
            lambda c: c.citecheck("Draft https://example.com.", idempotency_key="k"),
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


def test_citecheck_and_wait_preserves_idempotent_replayed(client: Any, clock: list[float]) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/citecheck").respond(
            202,
            json={"citecheck_id": "cc_1", "status": "queued"},
            headers={"Idempotent-Replayed": "true"},
        )
        r.get("/citechecks/cc_1").respond(200, json=_CITECHECK_DONE)
        out = client.citecheck_and_wait("Draft https://example.com.", idempotency_key="k")
    assert out.idempotent_replayed is True

    with respx.mock(base_url=BASE) as r:
        r.post("/citecheck").respond(202, json={"citecheck_id": "cc_1", "status": "queued"})
        r.get("/citechecks/cc_1").respond(200, json=_CITECHECK_DONE)
        fresh = client.citecheck_and_wait("Draft https://example.com.", idempotency_key="k2")
    assert fresh.idempotent_replayed is False


def test_verify_and_wait_and_wait_preserve_idempotent_replayed(client: Any, clock: list[float]) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/verify").respond(
            202,
            json={"task_id": "t_1", "status": "processing"},
            headers={"Idempotent-Replayed": "true"},
        )
        r.get("/verify/status/t_1").respond(200, json=_VERIFY_DONE_STATUS)
        out = client.verify_and_wait("Water boils at 100 C.", idempotency_key="k")
    assert out.idempotent_replayed is True
    assert out.http_status is None
    assert pickle.loads(pickle.dumps(out)).idempotent_replayed is True

    with respx.mock(base_url=BASE) as r:
        r.post("/verify").respond(
            202,
            json={"task_id": "t_1", "status": "processing"},
            headers={"Idempotent-Replayed": "true"},
        )
        r.get("/verify/status/t_1").respond(200, json=_VERIFY_DONE_STATUS)
        accepted = client.verify("Water boils at 100 C.", idempotency_key="k")
        waited = client.wait(accepted)
    assert accepted.idempotent_replayed is True
    assert waited.idempotent_replayed is True

    with respx.mock(base_url=BASE) as r:
        r.post("/verify").respond(202, json={"task_id": "t_1", "status": "processing"})
        r.get("/verify/status/t_1").respond(200, json=_VERIFY_DONE_STATUS)
        fresh = client.verify_and_wait("Water boils at 100 C.", idempotency_key="k2")
    assert fresh.idempotent_replayed is False


def test_verify_batch_and_wait_preserves_idempotent_replayed(client: Any, clock: list[float]) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/verify/batch").respond(
            202,
            json={"batch_id": "b_1", "items": [{"task_id": "t_1", "claim": "Water boils at 100 C."}]},
            headers={"Idempotent-Replayed": "true"},
        )
        r.get("/verify/status/t_1").respond(200, json=_VERIFY_DONE_STATUS)
        items = client.verify_batch_and_wait(claims=[{"claim": "Water boils at 100 C."}], idempotency_key="k")
    assert len(items) == 1
    assert items[0].idempotent_replayed is True
    assert items[0].http_status is None
    assert items[0].verification is not None
    assert items[0].verification.idempotent_replayed is True
    assert items[0].status_detail is not None
    assert items[0].status_detail.idempotent_replayed is True

    with respx.mock(base_url=BASE) as r:
        r.post("/verify/batch").respond(
            202,
            json={"batch_id": "b_1", "items": [{"task_id": "t_1", "claim": "Water boils at 100 C."}]},
        )
        r.get("/verify/status/t_1").respond(200, json=_VERIFY_DONE_STATUS)
        fresh = client.verify_batch_and_wait(claims=[{"claim": "Water boils at 100 C."}], idempotency_key="k2")
    assert fresh[0].idempotent_replayed is False
    assert fresh[0].verification is not None and fresh[0].verification.idempotent_replayed is False


def test_wait_on_replayed_batch_and_select_items_preserves_idempotent_replayed(client: Any, clock: list[float]) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/verify/batch").respond(
            202,
            json={"batch_id": "b_1", "items": [{"task_id": "t_1", "claim": "Water boils at 100 C."}]},
            headers={"Idempotent-Replayed": "true"},
        )
        r.get("/verify/status/t_1").respond(200, json=_VERIFY_DONE_STATUS)
        batch = client.verify_batch(claims=[{"claim": "Water boils at 100 C."}], idempotency_key="k")
        assert batch.idempotent_replayed is True
        assert batch.items[0].idempotent_replayed is True
        waited = client.wait(batch.items[0])
    assert waited.idempotent_replayed is True

    with respx.mock(base_url=BASE) as r:
        r.post("/verify/t_0/select").respond(
            202,
            json={"batch_id": "b_2", "items": [{"task_id": "t_1", "claim": "Water boils at 100 C."}]},
            headers={"Idempotent-Replayed": "true"},
        )
        r.get("/verify/status/t_1").respond(200, json=_VERIFY_DONE_STATUS)
        selected = client.select("t_0", claims=["Water boils at 100 C."], idempotency_key="k2")
        assert selected.idempotent_replayed is True
        assert selected.items[0].idempotent_replayed is True
        waited_select = client.wait(selected.items[0])
    assert waited_select.idempotent_replayed is True

    with respx.mock(base_url=BASE) as r:
        r.post("/verify/batch").respond(
            202,
            json={"batch_id": "b_3", "items": [{"task_id": "t_1", "claim": "Water boils at 100 C."}]},
        )
        r.get("/verify/status/t_1").respond(200, json=_VERIFY_DONE_STATUS)
        fresh_batch = client.verify_batch(claims=[{"claim": "Water boils at 100 C."}], idempotency_key="k3")
        assert fresh_batch.idempotent_replayed is False
        assert fresh_batch.items[0].idempotent_replayed is False
        assert client.wait(fresh_batch.items[0]).idempotent_replayed is False


def test_verify_batch_and_wait_preserves_replayed_on_failed_and_timeout_items(client: Any, clock: list[float]) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/verify/batch").respond(
            202,
            json={
                "batch_id": "b_1",
                "items": [
                    {"task_id": "t_fail", "claim": "A."},
                    {"task_id": "t_slow", "claim": "B."},
                ],
            },
            headers={"Idempotent-Replayed": "true"},
        )
        r.get("/verify/status/t_fail").respond(
            200,
            json={"task_id": "t_fail", "status": "failed", "failure": {"code": "internal", "retryable": False}},
        )
        r.get("/verify/status/t_slow").respond(200, json={"task_id": "t_slow", "status": "processing"})
        items = client.verify_batch_and_wait(
            claims=[{"claim": "A."}, {"claim": "B."}],
            idempotency_key="k",
            timeout=0,
        )
    assert [it.status for it in items] == ["failed", "timeout"]
    assert all(it.idempotent_replayed is True for it in items)
    assert items[0].status_detail is not None and items[0].status_detail.idempotent_replayed is True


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


@pytest.mark.sync_only
def test_overridden_wait_returning_none_does_not_crash_on_replay() -> None:
    class _CustomLenz(Lenz):
        def wait(self, *args: Any, **kwargs: Any) -> Any:
            return None

    with _CustomLenz(api_key=KEY, max_retries=0) as custom, respx.mock(base_url=BASE) as r:
        r.post("/verify").respond(
            202,
            json={"task_id": "t_1", "status": "processing"},
            headers={"Idempotent-Replayed": "true"},
        )
        assert custom.verify_and_wait("Water.", idempotency_key="k") is None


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
        r.post("/assess").respond(200, json=_ASSESS_BODY, headers={"Idempotent-Replayed": "true"})
        replayed = client.assess("Water boils at 100 C.", idempotency_key="k")
    with respx.mock(base_url=BASE) as r:
        r.post("/assess").respond(200, json=_ASSESS_BODY)
        fresh = client.assess("Water boils at 100 C.", idempotency_key="k2")

    assert replayed.idempotent_replayed is True
    assert fresh.idempotent_replayed is False
    # Nested models do not inherit top-level replay metadata.
    assert replayed.claims[0].idempotent_replayed is False
    # Outside model_dump(), like http_status and headers.
    assert "idempotent_replayed" not in replayed.model_dump()
    # Body equality holds regardless of replay header.
    assert replayed == fresh
    # Pickling and copying preserve idempotent_replayed.
    assert pickle.loads(pickle.dumps(replayed)).idempotent_replayed is True
    assert replayed.model_copy(deep=True).idempotent_replayed is True
    # Hand-built and plain-dict validated models default to False.
    assert ReviewStarted(review_id="r").idempotent_replayed is False
    assert Check(check_id="c").idempotent_replayed is False
    assert AssessResponse.model_validate(_ASSESS_BODY).idempotent_replayed is False


def test_get_endpoints_and_wait_for_review_default_to_false(client: Any, clock: list[float]) -> None:
    with respx.mock(base_url=BASE) as r:
        r.get("/reviews/rev_1").respond(200, json=_REVIEW_DONE)
        r.get("/checks/chk_1").respond(200, json=_CHECK_DONE)
        r.get("/me/usage").respond(200, json={"plan": "pro"})
        assert client.get_review("rev_1").idempotent_replayed is False
        assert client.wait_for_review("rev_1").idempotent_replayed is False
        assert client.get_check("chk_1").idempotent_replayed is False
        assert client.usage().idempotent_replayed is False
