"""Review continuation tests: ``continue_review``, ``continue_review_and_wait``,
``wait_for_review(run_id=...)``, ``run_id``, ``item_id``, ``pending_verifiers``,
continuation webhooks, and CLI ``--continue`` / ``--resume --run-id``.

Most client tests run against BOTH ``Lenz`` and ``AsyncLenz`` via ``any_client``.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest
import respx
from conftest import AnyClient, make_client
from typer.testing import CliRunner

import lenz_io
from lenz_io import (
    REVIEW_CONTINUATION_EVENTS,
    AsyncLenz,
    Finding,
    Lenz,
    LenzError,
    LenzGoneError,
    LenzInvalidResponseError,
    LenzNotFoundError,
    LenzUsageError,
    LenzWebhooks,
    ReviewContinuation,
    ReviewContinuationEvent,
    ReviewContinuationProgress,
    ReviewContinuationWebhookPayload,
    ReviewContinueAccepted,
    ReviewFailed,
    ReviewFull,
    ReviewIssues,
    ReviewTimeout,
    UncheckedItem,
    parse_webhook,
)
from lenz_io.cli import _run, app as app_mod, config as cfg, normalize_argv
from lenz_io.cli.app import app
from lenz_io.cli.render import Output

BASE = "https://lenz.io/api/v1"
SECRET = "whsec_wave_a_test"
runner = CliRunner()


def _cont_payload(
    *,
    run_id: str = "run_01",
    status: str = "queued",
    total: int = 2,
    completed: int = 0,
    failed: int = 0,
    remaining: int | None = None,
    credits: dict[str, Any] | None = None,
    failure: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rem = max(0, total - completed - failed) if remaining is None else remaining
    body: dict[str, Any] = {
        "run_id": run_id,
        "status": status,
        "progress": {
            "total": total,
            "completed": completed,
            "failed": failed,
            "remaining": rem,
        },
    }
    if credits is not None:
        body["credits"] = credits
    if failure is not None:
        body["failure"] = failure
    return body


def _accepted_payload(
    *,
    review_id: str = "rev_1",
    run_id: str = "run_01",
    status: str = "queued",
    poll_after_seconds: int = 3,
    total: int = 2,
) -> dict[str, Any]:
    return {
        "review_id": review_id,
        "continuation": _cont_payload(run_id=run_id, status=status, total=total),
        "poll_after_seconds": poll_after_seconds,
    }


def _review_payload(
    *,
    review_id: str = "rev_1",
    status: str = "completed",
    result: str = "issues_found",
    view: str = "full",
    continuation: dict[str, Any] | None = None,
    pending_verifiers: list[str] | None = None,
    findings: list[dict[str, Any]] | None = None,
    unchecked: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "review_id": review_id,
        "view": view,
        "status": status,
        "result": result,
        "credits": {"charged": 2},
        "findings": findings
        if findings is not None
        else [
            {
                "item_id": "itm_fact_0",
                "index": 0,
                "verifier": "fact",
                "status": "completed",
                "triage": "fix",
                "statement": "The treaty entered into force in 2020.",
                "verdict": "Inaccurate",
                "confidence": "high",
                "rationale": "It entered into force on 1 January 2021.",
            }
        ],
        "unchecked": unchecked if unchecked is not None else [],
        "pending_verifiers": pending_verifiers if pending_verifiers is not None else [],
    }
    if continuation is not None:
        body["continuation"] = continuation
    return body


def _sign(body: bytes, secret: str = SECRET) -> str:
    mac = hmac.new(secret.encode(), body, hashlib.sha256)
    return f"sha256={mac.hexdigest()}"


# ── sync + async client tests (via any_client) ─────────────────────────────


@pytest.mark.usefixtures("any_client")
class TestContinueReview:
    @pytest.fixture()
    def c(self) -> Iterator[Any]:
        with make_client(api_key="lenz_test_key") as client:
            yield client

    def test_202_returns_accepted_model_and_headers(self, c: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/reviews/rev_1/continue").respond(
                202,
                json=_accepted_payload(review_id="rev_1", run_id="run_abc", poll_after_seconds=4, total=3),
                headers={
                    "Location": "/api/v1/reviews/rev_1?run_id=run_abc",
                    "Retry-After": "4",
                    "Idempotent-Replayed": "true",
                },
            )
            res = c.continue_review("rev_1", verifiers=["fact", "citation"], max_checks=10, idempotency_key="k1")

        assert isinstance(res, ReviewContinueAccepted)
        assert res.http_status == 202
        assert res.review_id == "rev_1"
        assert res.run_id == "run_abc"
        assert res.continuation.run_id == "run_abc"
        assert res.continuation.status == "queued"
        assert isinstance(res.continuation.progress, ReviewContinuationProgress)
        assert res.continuation.progress.model_dump() == {"total": 3, "completed": 0, "failed": 0, "remaining": 3}
        assert res.poll_after_seconds == 4
        assert res.headers.get("location") == "/api/v1/reviews/rev_1?run_id=run_abc"
        assert res.headers.get("retry-after") == "4"
        assert res.idempotent_replayed is True
        assert res.settled_by_conflict is False
        assert res.raw is not None and res.raw["review_id"] == "rev_1"

        req = route.calls.last.request
        assert req.headers["Idempotency-Key"] == "k1"
        assert json.loads(req.content) == {"verifiers": ["fact", "citation"], "max_checks": 10}

    def test_200_returns_review_full_immediately(self, c: Any) -> None:
        body = _review_payload(review_id="rev_1", result="clean", findings=[])
        with respx.mock(base_url=BASE) as r:
            route = r.post("/reviews/rev_1/continue").respond(
                200,
                json=body,
                headers={"Idempotent-Replayed": "true"},
            )
            res = c.continue_review("rev_1", item_ids=["itm_1", "itm_2"])

        assert isinstance(res, ReviewFull)
        assert res.http_status == 200
        assert res.review_id == "rev_1"
        assert res.result == "clean"
        assert res.idempotent_replayed is True
        assert json.loads(route.calls.last.request.content) == {"item_ids": ["itm_1", "itm_2"]}

    def test_empty_default_body_and_idempotency_false(self, c: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/reviews/rev_1/continue").respond(200, json=_review_payload(review_id="rev_1"))
            c.continue_review("rev_1", idempotency=False)
        req = route.calls.last.request
        assert json.loads(req.content) == {}
        assert "Idempotency-Key" not in req.headers

    def test_409_idempotency_conflict_naming_continuation_settles(self, c: Any) -> None:
        conflict_body = {
            "detail": "Request with this Idempotency-Key is already in progress.",
            "code": "idempotency_conflict",
            "review_id": "rev_1",
            "continuation": _cont_payload(run_id="run_existing", status="running", total=4, completed=1),
            "poll_after_seconds": 3,
        }
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_1/continue").respond(409, json=conflict_body)
            res = c.continue_review("rev_1", idempotency_key="same-key")

        assert isinstance(res, ReviewContinueAccepted)
        assert res.http_status == 409
        assert res.review_id == "rev_1"
        assert res.run_id == "run_existing"
        assert res.settled_by_conflict is True
        assert res.idempotent_replayed is False

    def test_409_flat_run_id_settles_and_mismatched_review_id_does_not(self, c: Any) -> None:
        flat_body = {
            "detail": "Request with this Idempotency-Key is already in progress.",
            "code": "idempotency_conflict",
            "review_id": "rev_1",
            "run_id": "run_flat",
        }
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_1/continue").respond(409, json=flat_body)
            res = c.continue_review("rev_1", idempotency_key="same-flat")
        assert isinstance(res, ReviewContinueAccepted)
        assert res.review_id == "rev_1"
        assert res.run_id == "run_flat"
        assert res.settled_by_conflict is True

        mismatched = {
            "detail": "Request with this Idempotency-Key is already in progress.",
            "code": "idempotency_conflict",
            "review_id": "rev_OTHER",
            "run_id": "run_other",
        }
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_1/continue").respond(409, json=mismatched)
            with pytest.raises(LenzError) as exc_info:
                c.continue_review("rev_1", idempotency_key="same-other", max_retries=0)
        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "idempotency_conflict"

    def test_409_review_running_raises_non_retryable_error(self, c: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_1/continue").respond(
                409,
                json={"detail": "A run is already in progress for this review.", "code": "review_running"},
            )
            with pytest.raises(LenzError) as exc_info:
                c.continue_review("rev_1")
        assert exc_info.value.status_code == 409
        assert exc_info.value.code == "review_running"
        assert exc_info.value.retryable is False

    def test_410_content_expired_stays_plain_lenz_error_not_gone(self, c: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_1/continue").respond(
                410,
                json={"detail": "The original document text has expired.", "code": "content_expired"},
            )
            with pytest.raises(LenzError) as exc_info:
                c.continue_review("rev_1")
        assert not isinstance(exc_info.value, LenzGoneError)
        assert exc_info.value.status_code == 410
        assert exc_info.value.code == "content_expired"
        assert exc_info.value.retryable is False

    def test_malformed_202_and_200_raise_invalid_response(self, c: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_1/continue").respond(202, json={"review_id": "rev_1"})
            with pytest.raises(LenzInvalidResponseError):
                c.continue_review("rev_1")

        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_1/continue").respond(200, json={"review_id": "other", "status": "completed"})
            with pytest.raises(LenzInvalidResponseError):
                c.continue_review("rev_1")

    @pytest.mark.parametrize(
        ("review_id", "kwargs", "code", "param"),
        [
            ("", {}, "invalid_id", "review_id"),
            ("..", {}, "invalid_id", "review_id"),
            ("rev_1", {"item_ids": ["itm_1"], "verifiers": ["fact"]}, "conflicting_input", "item_ids"),
            ("rev_1", {"item_ids": []}, "empty_list", "item_ids"),
            ("rev_1", {"item_ids": "itm_1"}, "invalid_argument", "item_ids"),
            ("rev_1", {"item_ids": [123]}, "invalid_argument", "item_ids[0]"),
            ("rev_1", {"item_ids": ["itm_1", "   "]}, "blank_item", "item_ids[1]"),
            ("rev_1", {"item_ids": [f"itm_{i}" for i in range(201)]}, "invalid_argument", "item_ids"),
            ("rev_1", {"verifiers": []}, "empty_list", "verifiers"),
            ("rev_1", {"verifiers": "fact"}, "invalid_argument", "verifiers"),
            ("rev_1", {"verifiers": ["bogus"]}, "invalid_argument", "verifiers"),
            ("rev_1", {"max_checks": 0}, "invalid_argument", "max_checks"),
            ("rev_1", {"max_checks": -2}, "invalid_argument", "max_checks"),
            ("rev_1", {"max_checks": True}, "invalid_argument", "max_checks"),
            ("rev_1", {"max_checks": "5"}, "invalid_argument", "max_checks"),
        ],
    )
    def test_validation_errors(self, c: Any, review_id: str, kwargs: dict[str, Any], code: str, param: str) -> None:
        with pytest.raises(LenzUsageError) as exc_info:
            c.continue_review(review_id, **kwargs)
        assert exc_info.value.code == code
        assert exc_info.value.param == param


@pytest.mark.usefixtures("any_client")
class TestContinueReviewAndWait:
    @pytest.fixture()
    def c(self) -> Iterator[Any]:
        with make_client(api_key="lenz_test_key") as client:
            yield client

    def test_200_returns_immediately_without_polling(self, c: Any) -> None:
        seen: list[ReviewFull] = []
        with respx.mock(base_url=BASE, assert_all_called=False) as r:
            r.post("/reviews/rev_1/continue").respond(
                200,
                json=_review_payload(review_id="rev_1", result="clean", findings=[]),
                headers={"Idempotent-Replayed": "true"},
            )
            get_route = r.get("/reviews/rev_1").respond(200, json=_review_payload(review_id="rev_1"))
            res = c.continue_review_and_wait("rev_1", on_update=seen.append)

        assert isinstance(res, ReviewFull)
        assert res.result == "clean"
        assert res.idempotent_replayed is True
        assert get_route.call_count == 0
        assert seen == []

    def test_202_polls_with_run_id_until_continuation_completed(self, c: Any, any_client: AnyClient) -> None:
        # Parent review.status is already "completed" throughout — only continuation.status advances!
        p1 = _review_payload(
            review_id="rev_1",
            status="completed",
            continuation=_cont_payload(run_id="run_9", status="queued", total=2, completed=0),
        )
        p2 = _review_payload(
            review_id="rev_1",
            status="completed",
            continuation=_cont_payload(run_id="run_9", status="running", total=2, completed=1),
        )
        p3 = _review_payload(
            review_id="rev_1",
            status="completed",
            continuation=_cont_payload(
                run_id="run_9",
                status="completed",
                total=2,
                completed=2,
                credits={"charged": 2},
            ),
            findings=[
                {
                    "item_id": "itm_fact_0",
                    "index": 0,
                    "verifier": "fact",
                    "status": "completed",
                    "triage": "ok",
                    "statement": "S0",
                    "verdict": "Accurate",
                },
                {
                    "item_id": "itm_cit_1",
                    "index": 1,
                    "verifier": "citation",
                    "status": "completed",
                    "triage": "fix",
                    "statement": "S1",
                    "verdict": "Unsupported",
                },
            ],
        )

        updates: list[str | None] = []
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_1/continue").respond(
                202,
                json=_accepted_payload(review_id="rev_1", run_id="run_9", poll_after_seconds=2),
                headers={"Idempotent-Replayed": "true"},
            )
            get_route = r.get("/reviews/rev_1").mock(
                side_effect=[
                    httpx.Response(200, json=p1),
                    httpx.Response(503, json={"detail": "busy"}),
                    httpx.Response(200, json=p2),
                    httpx.Response(200, json=p2),  # duplicate: should not fire on_update twice
                    httpx.Response(200, json=p3),
                ]
            )
            res = c.continue_review_and_wait(
                "rev_1",
                max_checks=10,
                on_update=lambda rev: updates.append(rev.continuation.status if rev.continuation else None),
            )

        assert res.continuation is not None
        assert res.continuation.run_id == "run_9"
        assert res.continuation.status == "completed"
        assert res.continuation.credits is not None and res.continuation.credits.charged == 2
        assert len(res.findings) == 2
        assert res.findings[1].item_id == "itm_cit_1"
        assert res.idempotent_replayed is True
        assert updates == ["queued", "running", "completed"]
        assert get_route.call_count == 5
        for call in get_route.calls:
            assert call.request.url.params.get("run_id") == "run_9"
        assert any_client.slept

    def test_failed_continuation_raises_review_failed_with_run_id(self, c: Any) -> None:
        failed_poll = _review_payload(
            review_id="rev_1",
            status="completed",
            continuation=_cont_payload(
                run_id="run_fail",
                status="failed",
                total=2,
                completed=0,
                failed=2,
                failure={
                    "code": "upstream_unavailable",
                    "detail": "Providers unavailable.",
                    "hint": "Try again later.",
                    "failure_class": "upstream_unavailable",
                    "retryable": True,
                },
            ),
        )
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_1/continue").respond(
                202, json=_accepted_payload(review_id="rev_1", run_id="run_fail", poll_after_seconds=1)
            )
            r.get("/reviews/rev_1").respond(200, json=failed_poll)
            with pytest.raises(ReviewFailed) as exc_info:
                c.continue_review_and_wait("rev_1")

        err = exc_info.value
        assert err.review_id == "rev_1"
        assert err.run_id == "run_fail"
        assert err.error_code == "upstream_unavailable"
        assert err.retryable is True
        assert err.review is not None and err.review.continuation is not None

    def test_cancelled_continuation_raises_review_failed_cancelled(self, c: Any) -> None:
        cancelled_poll = _review_payload(
            review_id="rev_1",
            status="completed",
            continuation=_cont_payload(run_id="run_can", status="cancelled", total=2, completed=1),
        )
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_1/continue").respond(
                202, json=_accepted_payload(review_id="rev_1", run_id="run_can", poll_after_seconds=1)
            )
            r.get("/reviews/rev_1").respond(200, json=cancelled_poll)
            with pytest.raises(ReviewFailed) as exc_info:
                c.continue_review_and_wait("rev_1")

        err = exc_info.value
        assert err.review_id == "rev_1"
        assert err.run_id == "run_can"
        assert err.failure_class == "cancelled"
        assert err.retryable is False

    def test_timeout_raises_review_timeout_with_run_id_and_partial(self, c: Any, any_client: AnyClient) -> None:
        any_client.install_clock([0.0])
        running_poll = _review_payload(
            review_id="rev_1",
            status="completed",
            continuation=_cont_payload(run_id="run_slow", status="running", total=5, completed=1),
        )
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_1/continue").respond(
                202, json=_accepted_payload(review_id="rev_1", run_id="run_slow", poll_after_seconds=5)
            )
            r.get("/reviews/rev_1").respond(200, json=running_poll)
            with pytest.raises(ReviewTimeout) as exc_info:
                c.continue_review_and_wait("rev_1", timeout=3.0)

        err = exc_info.value
        assert err.review_id == "rev_1"
        assert err.run_id == "run_slow"
        assert err.partial is not None
        assert err.partial.continuation is not None and err.partial.continuation.run_id == "run_slow"

    def test_unreadable_terminal_continuation_poll_fails_fast(self, c: Any) -> None:
        bad_terminal = {
            "review_id": "rev_1",
            "status": "completed",
            "findings": [{"index": "not-an-int"}],
            "continuation": {"run_id": "run_bad", "status": "completed"},
        }
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_1/continue").respond(
                202, json=_accepted_payload(review_id="rev_1", run_id="run_bad", poll_after_seconds=1)
            )
            get_route = r.get("/reviews/rev_1").respond(200, json=bad_terminal)
            with pytest.raises(LenzInvalidResponseError):
                c.continue_review_and_wait("rev_1", timeout=10.0)
        assert get_route.call_count == 1

    def test_unreadable_running_continuation_poll_retries_and_recovers(self, c: Any) -> None:
        bad_running = {
            "review_id": "rev_1",
            "status": "completed",
            "findings": [{"index": "not-an-int"}],
            "continuation": {"run_id": "run_rec", "status": "running"},
        }
        good_done = _review_payload(
            review_id="rev_1",
            status="completed",
            continuation=_cont_payload(run_id="run_rec", status="completed", total=1, completed=1),
        )
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_1/continue").respond(
                202, json=_accepted_payload(review_id="rev_1", run_id="run_rec", poll_after_seconds=1)
            )
            get_route = r.get("/reviews/rev_1").mock(
                side_effect=[httpx.Response(200, json=bad_running), httpx.Response(200, json=good_done)]
            )
            res = c.continue_review_and_wait("rev_1", timeout=10.0)
        assert get_route.call_count == 2
        assert res.continuation is not None and res.continuation.status == "completed"

    def test_poll_rejects_missing_or_mismatched_continuation_run_id(self, c: Any) -> None:
        missing_run = _review_payload(
            review_id="rev_1",
            status="completed",
            continuation={"status": "completed", "progress": {"total": 1, "completed": 1, "failed": 0, "remaining": 0}},
        )
        wrong_run = _review_payload(
            review_id="rev_1",
            status="completed",
            continuation=_cont_payload(run_id="run_OTHER", status="completed", total=1, completed=1),
        )
        right_run = _review_payload(
            review_id="rev_1",
            status="completed",
            continuation=_cont_payload(run_id="run_expected", status="completed", total=1, completed=1),
        )
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_1/continue").respond(
                202, json=_accepted_payload(review_id="rev_1", run_id="run_expected", poll_after_seconds=1)
            )
            get_route = r.get("/reviews/rev_1").mock(
                side_effect=[
                    httpx.Response(200, json=missing_run),
                    httpx.Response(200, json=wrong_run),
                    httpx.Response(200, json=right_run),
                ]
            )
            res = c.continue_review_and_wait("rev_1", timeout=10.0)
        assert get_route.call_count == 3
        assert res.continuation is not None and res.continuation.run_id == "run_expected"

    def test_wait_for_review_with_run_id_polls_continuation(self, c: Any) -> None:
        running = _review_payload(
            review_id="rev_1",
            status="completed",
            continuation=_cont_payload(run_id="run_res_1", status="running", total=2, completed=1),
        )
        done = _review_payload(
            review_id="rev_1",
            status="completed",
            continuation=_cont_payload(run_id="run_res_1", status="completed", total=2, completed=2),
        )
        with respx.mock(base_url=BASE) as r:
            get_route = r.get("/reviews/rev_1").mock(
                side_effect=[httpx.Response(200, json=running), httpx.Response(200, json=done)]
            )
            res = c.wait_for_review("rev_1", run_id="run_res_1", timeout=10.0)
        assert get_route.call_count == 2
        assert all(call.request.url.params.get("run_id") == "run_res_1" for call in get_route.calls)
        assert res.continuation is not None and res.continuation.status == "completed"

        with pytest.raises(LenzUsageError) as exc_info:
            c.wait_for_review("rev_1", run_id="  ")
        assert exc_info.value.code == "invalid_argument" and exc_info.value.param == "run_id"

    def test_404_during_poll_fails_fast(self, c: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_1/continue").respond(
                202, json=_accepted_payload(review_id="rev_1", run_id="run_404", poll_after_seconds=1)
            )
            r.get("/reviews/rev_1").respond(404, json={"detail": "Not found", "code": "not_found"})
            with pytest.raises(LenzNotFoundError):
                c.continue_review_and_wait("rev_1")


def test_async_continue_review_and_wait_cancel_on_abort_sends_run_id() -> None:
    async def run() -> list[httpx.Request]:
        cancelled_reqs: list[httpx.Request] = []
        poll_started = asyncio.Event()

        def handle_get(request: httpx.Request) -> httpx.Response:
            poll_started.set()
            return httpx.Response(
                200,
                json=_review_payload(
                    review_id="rev_1",
                    status="completed",
                    continuation=_cont_payload(run_id="run_abort", status="running", total=3, completed=0),
                ),
            )

        def handle_cancel(request: httpx.Request) -> httpx.Response:
            cancelled_reqs.append(request)
            return httpx.Response(
                200,
                json=_review_payload(
                    review_id="rev_1",
                    status="completed",
                    continuation=_cont_payload(run_id="run_abort", status="cancelled", total=3, completed=0),
                ),
            )

        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_1/continue").respond(
                202, json=_accepted_payload(review_id="rev_1", run_id="run_abort", poll_after_seconds=30)
            )
            r.get("/reviews/rev_1").mock(side_effect=handle_get)
            r.post("/reviews/rev_1/cancel").mock(side_effect=handle_cancel)

            async with AsyncLenz(api_key="lenz_test_key") as client:
                task = asyncio.create_task(client.continue_review_and_wait("rev_1", cancel_on_abort=True))
                await poll_started.wait()
                await asyncio.sleep(0.01)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

        return cancelled_reqs

    reqs = asyncio.run(run())
    assert len(reqs) == 1
    assert reqs[0].url.params.get("run_id") == "run_abort"


def test_async_cancel_on_abort_logs_run_id_when_continuation_lost_race(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    async def run() -> None:
        poll_started = asyncio.Event()

        def handle_get(_request: httpx.Request) -> httpx.Response:
            poll_started.set()
            return httpx.Response(
                200,
                json=_review_payload(
                    review_id="rev_1",
                    status="cancelled",  # even if parent status is cancelled, continuation completed!
                    continuation=_cont_payload(run_id="run_race", status="running", total=1, completed=0),
                ),
            )

        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_1/continue").respond(
                202, json=_accepted_payload(review_id="rev_1", run_id="run_race", poll_after_seconds=30)
            )
            r.get("/reviews/rev_1").mock(side_effect=handle_get)
            r.post("/reviews/rev_1/cancel").respond(
                200,
                json=_review_payload(
                    review_id="rev_1",
                    status="cancelled",
                    continuation=_cont_payload(run_id="run_race", status="completed", total=1, completed=1),
                ),
            )
            async with AsyncLenz(api_key="lenz_test_key") as client:
                task = asyncio.create_task(client.continue_review_and_wait("rev_1", cancel_on_abort=True))
                await poll_started.wait()
                await asyncio.sleep(0.01)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

    caplog.set_level(logging.WARNING, logger="lenz_io")
    asyncio.run(run())
    warnings = [rec.message for rec in caplog.records if "cancel_on_abort" in rec.message]
    assert len(warnings) == 1
    assert "run_race" in warnings[0]
    assert "completed" in warnings[0]


def test_async_original_review_cancel_on_abort_scopes_run_id_to_review_id() -> None:
    async def run() -> list[httpx.Request]:
        cancelled_reqs: list[httpx.Request] = []
        poll_started = asyncio.Event()

        def handle_get(_request: httpx.Request) -> httpx.Response:
            poll_started.set()
            return httpx.Response(200, json=_review_payload(review_id="rev_orig", status="running"))

        def handle_cancel(request: httpx.Request) -> httpx.Response:
            cancelled_reqs.append(request)
            return httpx.Response(200, json=_review_payload(review_id="rev_orig", status="cancelled"))

        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json={"review_id": "rev_orig", "status": "queued"})
            r.get("/reviews/rev_orig").mock(side_effect=handle_get)
            r.post("/reviews/rev_orig/cancel").mock(side_effect=handle_cancel)
            async with AsyncLenz(api_key="lenz_test_key") as client:
                task = asyncio.create_task(client.review_and_wait("Draft.", cancel_on_abort=True))
                await poll_started.wait()
                await asyncio.sleep(0.01)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        return cancelled_reqs

    reqs = asyncio.run(run())
    assert len(reqs) == 1
    assert reqs[0].url.params.get("run_id") == "rev_orig"


# ── get_review / cancel_review run_id + models ─────────────────────────────


@pytest.mark.usefixtures("any_client")
class TestRunIdAndModels:
    @pytest.fixture()
    def c(self) -> Iterator[Any]:
        with make_client(api_key="lenz_test_key") as client:
            yield client

    def test_get_review_with_run_id_full_and_issues(self, c: Any) -> None:
        cont = _cont_payload(run_id="run_7", status="running", total=4, completed=2)
        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews/rev_1").mock(
                side_effect=[
                    httpx.Response(
                        200,
                        json=_review_payload(
                            review_id="rev_1",
                            continuation=cont,
                            pending_verifiers=["math", "reference"],
                        ),
                    ),
                    httpx.Response(
                        200,
                        json=_review_payload(
                            review_id="rev_1",
                            view="issues",
                            continuation=cont,
                            pending_verifiers=["logic"],
                        ),
                    ),
                ]
            )
            full = c.get_review("rev_1", run_id="run_7", triage=["fix"])
            issues = c.get_review("rev_1", view="issues", run_id="run_7")

        assert isinstance(full, ReviewFull)
        assert full.continuation is not None and full.continuation.run_id == "run_7"
        assert full.pending_verifiers == ["math", "reference"]
        assert route.calls[0].request.url.params.get("run_id") == "run_7"
        assert route.calls[0].request.url.params.get("triage") == "fix"

        assert isinstance(issues, ReviewIssues)
        assert issues.continuation is not None and issues.continuation.run_id == "run_7"
        assert issues.pending_verifiers == ["logic"]
        assert route.calls[1].request.url.params.get("view") == "issues"
        assert route.calls[1].request.url.params.get("run_id") == "run_7"

    def test_cancel_review_with_run_id(self, c: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/reviews/rev_1/cancel").respond(
                200,
                json=_review_payload(
                    review_id="rev_1",
                    continuation=_cont_payload(run_id="run_7", status="cancelled"),
                ),
            )
            res = c.cancel_review("rev_1", run_id="run_7")

        assert res.continuation is not None and res.continuation.status == "cancelled"
        req = route.calls.last.request
        assert req.url.params.get("run_id") == "run_7"
        assert req.content == b""
        assert "Idempotency-Key" not in req.headers

    def test_blank_run_id_refused_locally(self, c: Any) -> None:
        with pytest.raises(LenzUsageError) as e1:
            c.get_review("rev_1", run_id="   ")
        assert e1.value.code == "invalid_argument" and e1.value.param == "run_id"

        with pytest.raises(LenzUsageError) as e2:
            c.cancel_review("rev_1", run_id="")
        assert e2.value.code == "invalid_argument" and e2.value.param == "run_id"

    def test_item_id_across_all_six_verifiers_and_null_unchecked_index(self, c: Any) -> None:
        verifiers = ("fact", "citation", "math", "visual", "logic", "reference")
        review = ReviewFull.model_validate(
            _review_payload(
                findings=[
                    {
                        "item_id": f"itm_f_{i}",
                        "index": i,
                        "verifier": v,
                        "status": "completed",
                        "triage": "fix",
                        "statement": f"Finding for {v}",
                        "verdict": "Supported" if v == "citation" else "Inaccurate",
                    }
                    for i, v in enumerate(verifiers)
                ],
                unchecked=[
                    {
                        "item_id": f"itm_u_{i}",
                        "verifier": v,
                        "index": None if i % 2 else i,
                        "statement": f"Unchecked for {v}",
                    }
                    for i, v in enumerate(verifiers)
                ],
                pending_verifiers=["visual", "reference"],
            )
        )
        assert [f.item_id for f in review.findings] == [f"itm_f_{i}" for i in range(6)]
        assert review.unchecked is not None
        assert [u.item_id for u in review.unchecked] == [f"itm_u_{i}" for i in range(6)]
        assert review.unchecked[1].index is None
        assert review.pending_verifiers == ["visual", "reference"]

        # Omitted `index` defaults to None and omits `review_index` on legacy check().
        omitted_item = UncheckedItem.model_validate({"item_id": "itm_u_1", "verifier": "fact", "statement": "Test."})
        assert omitted_item.index is None
        with respx.mock(base_url=BASE) as r:
            route = r.post("/check").respond(200, json={"check_id": "chk_1", "status": "completed", "findings": []})
            c.check(items=[omitted_item], verifier="fact")
        assert json.loads(route.calls.last.request.content)["items"] == [{"statement": "Test."}]

    def test_public_exports_present(self) -> None:
        for name in (
            "REVIEW_CONTINUATION_EVENTS",
            "ReviewContinuation",
            "ReviewContinuationEvent",
            "ReviewContinuationProgress",
            "ReviewContinuationWebhookPayload",
            "ReviewContinueAccepted",
        ):
            assert name in lenz_io.__all__
            assert hasattr(lenz_io, name)
        assert ReviewContinuationEvent is ReviewContinuationWebhookPayload
        assert set(REVIEW_CONTINUATION_EVENTS) == {
            "review.continuation.completed",
            "review.continuation.failed",
            "review.continuation.cancelled",
        }
        assert Finding(index=0, verifier="fact", statement="A", item_id="itm_0").item_id == "itm_0"


# ── Continuation Webhooks ──────────────────────────────────────────────────


class TestContinuationWebhooks:
    @pytest.mark.parametrize(
        ("event_name", "status"),
        [
            ("review.continuation.completed", "completed"),
            ("review.continuation.failed", "failed"),
            ("review.continuation.cancelled", "cancelled"),
        ],
    )
    def test_parse_signed_and_unsigned_continuation_events(self, event_name: str, status: str) -> None:
        cont = _cont_payload(run_id="run_wh_1", status=status, total=2, completed=2 if status == "completed" else 0)
        review_dict = _review_payload(review_id="rev_wh_1", continuation=cont)
        payload = {
            "event": event_name,
            "event_id": "evt_cont_1",
            "review_id": "rev_wh_1",
            "run_id": "run_wh_1",
            "status": status,
            "attempt": 1,
            "delivered_at": datetime.now(timezone.utc).isoformat(),
            "continuation": cont,
            "review": review_dict,
        }
        raw = json.dumps(payload).encode()
        wh = LenzWebhooks(secret=SECRET)
        event = wh.parse(raw, {"X-Lenz-Signature": _sign(raw)})

        assert isinstance(event, ReviewContinuationEvent)
        assert isinstance(event, ReviewContinuationWebhookPayload)
        assert event.event == event_name
        assert event.event_id == "evt_cont_1"
        assert event.review_id == "rev_wh_1"
        assert event.run_id == "run_wh_1"
        assert event.task_id == "run_wh_1"
        assert event.status == status
        assert isinstance(event.continuation, ReviewContinuation)
        assert event.continuation.run_id == "run_wh_1"
        assert isinstance(event.review, ReviewFull)
        assert event.review.review_id == "rev_wh_1"
        assert event.raw["event_id"] == "evt_cont_1"

        # Unsigned parse_webhook produces the same typed event.
        direct = parse_webhook(payload)
        assert isinstance(direct, ReviewContinuationEvent)
        assert direct.run_id == "run_wh_1"

    def test_continuation_webhook_optional_nested_and_malformed_rejection(self) -> None:
        minimal = parse_webhook(
            {
                "event": "review.continuation.cancelled",
                "review_id": "rev_min",
                "run_id": "run_min",
                "status": "cancelled",
            }
        )
        assert isinstance(minimal, ReviewContinuationEvent)
        assert minimal.continuation is None
        assert minimal.review is None

        bad_nested = parse_webhook(
            {
                "event": "review.continuation.completed",
                "review_id": "rev_bad",
                "run_id": "run_bad",
                "status": "completed",
                "continuation": {"run_id": 123},
                "review": {"review_id": 123},
            }
        )
        assert isinstance(bad_nested, ReviewContinuationEvent)
        assert bad_nested.continuation is None
        assert bad_nested.review is None
        assert bad_nested.review_id == "rev_bad"
        assert bad_nested.run_id == "run_bad"


# ── CLI `lenz review --continue` ───────────────────────────────────────────


class TestCliReviewContinue:
    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
        monkeypatch.delenv("LENZ_BASE_URL", raising=False)
        monkeypatch.setenv("LENZ_API_KEY", "lenz_test_key")
        monkeypatch.setattr(cfg, "config_path", lambda: tmp_path / "config.json")
        monkeypatch.setattr("lenz_io.client.time.sleep", lambda s: None)
        monkeypatch.setattr(_run, "build_client", lambda **kw: Lenz(api_key="lenz_test_key"))

    def _invoke(self, *args: str) -> Any:
        return runner.invoke(app, normalize_argv(list(args)))

    def test_continue_202_polls_and_renders_json(self) -> None:
        running = _review_payload(
            review_id="rev_cli_1",
            status="completed",
            result="issues_found",
            continuation=_cont_payload(run_id="run_cli_1", status="running", total=2, completed=1),
        )
        done = _review_payload(
            review_id="rev_cli_1",
            status="completed",
            result="clean",
            findings=[],
            continuation=_cont_payload(run_id="run_cli_1", status="completed", total=2, completed=2),
        )
        with respx.mock(base_url=BASE) as r:
            post_route = r.post("/reviews/rev_cli_1/continue").respond(
                202, json=_accepted_payload(review_id="rev_cli_1", run_id="run_cli_1", poll_after_seconds=1)
            )
            get_route = r.get("/reviews/rev_cli_1").mock(
                side_effect=[httpx.Response(200, json=running), httpx.Response(200, json=done)]
            )
            res = self._invoke(
                "review",
                "--continue",
                "rev_cli_1",
                "--verifier",
                "fact",
                "--verifier",
                "citation",
                "--max-checks",
                "15",
                "--json",
            )

        assert res.exit_code == 0, res.output
        assert json.loads(post_route.calls.last.request.content) == {
            "verifiers": ["fact", "citation"],
            "max_checks": 15,
        }
        assert all(c.request.url.params.get("run_id") == "run_cli_1" for c in get_route.calls)
        parsed = json.loads(res.stdout)
        assert parsed["review_id"] == "rev_cli_1"
        assert parsed["continuation"]["status"] == "completed"

    def test_continue_200_immediate_with_item_ids(self) -> None:
        done = _review_payload(review_id="rev_cli_2", result="issues_found")
        with respx.mock(base_url=BASE) as r:
            post_route = r.post("/reviews/rev_cli_2/continue").respond(200, json=done)
            res = self._invoke(
                "review", "--continue", "rev_cli_2", "--item-id", "itm_a", "--item-id", "itm_b", "--json"
            )

        assert res.exit_code == 1, res.output
        assert json.loads(post_route.calls.last.request.content) == {"item_ids": ["itm_a", "itm_b"]}
        assert json.loads(res.stdout)["review_id"] == "rev_cli_2"

    def test_continue_detach_json_and_human(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_cli_3/continue").respond(
                202, json=_accepted_payload(review_id="rev_cli_3", run_id="run_det_1")
            )
            res_json = self._invoke("review", "--continue", "rev_cli_3", "--detach", "--json")
        assert res_json.exit_code == 0, res_json.output
        assert json.loads(res_json.stdout) == {
            "status": "submitted",
            "review_id": "rev_cli_3",
            "run_id": "run_det_1",
        }

        from rich.console import Console

        class _Pretty(Output):
            def __init__(self, *, json_mode: bool, no_color: bool) -> None:
                super().__init__(json_mode=json_mode, no_color=True)
                self.json_mode = json_mode
                self.console = Console(file=None, no_color=True, width=200, highlight=False)

        monkeypatch.setattr(app_mod, "Output", _Pretty)
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_cli_3/continue").respond(
                202, json=_accepted_payload(review_id="rev_cli_3", run_id="run_det_2")
            )
            res_human = self._invoke("review", "--continue", "rev_cli_3", "--detach")
        assert res_human.exit_code == 0, res_human.output
        assert "rev_cli_3" in res_human.output
        assert "--resume rev_cli_3 --run-id run_det_2" in res_human.output

    def test_continue_failed_and_cancelled_exit_2_render_and_block_export(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        from rich.console import Console

        class _Pretty(Output):
            def __init__(self, *, json_mode: bool, no_color: bool) -> None:
                super().__init__(json_mode=json_mode, no_color=True)
                self.json_mode = json_mode
                self.console = Console(file=None, no_color=True, width=200, highlight=False)

        monkeypatch.setattr(app_mod, "Output", _Pretty)

        failed_clean_parent = _review_payload(
            review_id="rev_clean",
            status="completed",
            result="clean",
            findings=[],
            continuation=_cont_payload(
                run_id="run_fail_cli",
                status="failed",
                total=2,
                completed=0,
                failed=2,
                failure={"code": "upstream_unavailable", "hint": "Provider down."},
            ),
        )
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_clean/continue").respond(
                202, json=_accepted_payload(review_id="rev_clean", run_id="run_fail_cli", poll_after_seconds=1)
            )
            r.get("/reviews/rev_clean").respond(200, json=failed_clean_parent)
            res_fail = self._invoke("review", "--continue", "rev_clean", "--issues")
        assert res_fail.exit_code == 2, res_fail.output
        assert "Continuation failed: Provider down." in res_fail.output
        assert "No issues." not in res_fail.output

        # Export must be blocked when continuation failed.
        export_out = tmp_path / "annotated.docx"
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_clean/continue").respond(
                202, json=_accepted_payload(review_id="rev_clean", run_id="run_fail_cli", poll_after_seconds=1)
            )
            r.get("/reviews/rev_clean").respond(200, json=failed_clean_parent)
            res_exp = self._invoke("review", "--continue", "rev_clean", "--export", str(export_out))
        assert res_exp.exit_code == 2
        assert not export_out.exists()

        cancelled_clean_parent = _review_payload(
            review_id="rev_clean",
            status="completed",
            result="clean",
            findings=[],
            continuation=_cont_payload(run_id="run_can_cli", status="cancelled", total=2, completed=0),
        )
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_clean/continue").respond(
                202, json=_accepted_payload(review_id="rev_clean", run_id="run_can_cli", poll_after_seconds=1)
            )
            r.get("/reviews/rev_clean").respond(200, json=cancelled_clean_parent)
            res_can = self._invoke("review", "--continue", "rev_clean")
        assert res_can.exit_code == 2, res_can.output
        assert "Continuation cancelled." in res_can.output

    def test_continue_issues_json_preserves_run_id_and_resume_with_run_id_polls(self) -> None:
        running = _review_payload(
            review_id="rev_r1",
            status="completed",
            result="clean",
            findings=[],
            continuation=_cont_payload(run_id="run_42", status="running", total=1, completed=0),
        )
        done = _review_payload(
            review_id="rev_r1",
            status="completed",
            result="issues_found",
            continuation=_cont_payload(run_id="run_42", status="completed", total=1, completed=1),
        )
        issues_view = _review_payload(
            review_id="rev_r1",
            view="issues",
            status="completed",
            result="issues_found",
            continuation=_cont_payload(run_id="run_42", status="completed", total=1, completed=1),
        )
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_r1/continue").respond(
                202, json=_accepted_payload(review_id="rev_r1", run_id="run_42", poll_after_seconds=1)
            )
            get_route = r.get("/reviews/rev_r1").mock(
                side_effect=[httpx.Response(200, json=done), httpx.Response(200, json=issues_view)]
            )
            res = self._invoke("review", "--continue", "rev_r1", "--issues", "--json")
        assert res.exit_code == 1, res.output
        assert get_route.calls[1].request.url.params.get("view") == "issues"
        assert get_route.calls[1].request.url.params.get("run_id") == "run_42"

        # `--resume rev_r1 --run-id run_42` polls until continuation completes even though parent is already completed.
        with respx.mock(base_url=BASE) as r:
            get_route = r.get("/reviews/rev_r1").mock(
                side_effect=[httpx.Response(200, json=running), httpx.Response(200, json=done)]
            )
            res_resume = self._invoke("review", "--resume", "rev_r1", "--run-id", "run_42", "--json")
        assert res_resume.exit_code == 1, res_resume.output
        assert get_route.call_count == 2
        assert all(c.request.url.params.get("run_id") == "run_42" for c in get_route.calls)

    def test_continue_timeout_includes_run_id_hint(self, monkeypatch: pytest.MonkeyPatch) -> None:
        now = [0.0]

        def fake_sleep(s: float) -> None:
            now[0] += s

        monkeypatch.setattr("lenz_io.client.time.monotonic", lambda: now[0])
        monkeypatch.setattr("lenz_io.client.time.sleep", fake_sleep)
        running = _review_payload(
            review_id="rev_to",
            status="completed",
            continuation=_cont_payload(run_id="run_to", status="running", total=3, completed=0),
        )
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_to/continue").respond(
                202, json=_accepted_payload(review_id="rev_to", run_id="run_to", poll_after_seconds=5)
            )
            r.get("/reviews/rev_to").respond(200, json=running)
            res = self._invoke("review", "--continue", "rev_to", "--timeout", "1", "--json")
        assert res.exit_code == 2
        err = json.loads(res.stdout)["error"]
        assert err["code"] == "timeout"
        assert "--resume rev_to --run-id run_to" in res.stdout

    def test_empty_continue_and_resume_ids_do_not_submit_new_review(self) -> None:
        with respx.mock(base_url=BASE, assert_all_called=False) as r:
            post_route = r.post("/review").respond(202, json={"review_id": "should_not_happen", "status": "queued"})
            res_empty = runner.invoke(
                app, normalize_argv(["review", "--continue", "", "--json"]), input="Some draft.\n"
            )
            res_blank = runner.invoke(
                app, normalize_argv(["review", "--continue", "   ", "--json"]), input="Some draft.\n"
            )
            res_resume = runner.invoke(app, normalize_argv(["review", "--resume", "", "--json"]), input="Some draft.\n")
        assert res_empty.exit_code == 2
        assert res_blank.exit_code == 2
        assert res_resume.exit_code == 2
        assert post_route.call_count == 0

    def test_continue_live_human_progress(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from rich.console import Console

        class _Pretty(Output):
            def __init__(self, *, json_mode: bool, no_color: bool) -> None:
                super().__init__(json_mode=json_mode, no_color=True)
                self.json_mode = json_mode
                self.console = Console(file=None, no_color=True, width=200, highlight=False)

        monkeypatch.setattr(app_mod, "Output", _Pretty)
        monkeypatch.setattr("lenz_io.cli.review.sys.stderr.isatty", lambda: True)
        running = _review_payload(
            review_id="rev_cli_4",
            status="completed",
            result="clean",
            findings=[],
            continuation=_cont_payload(run_id="run_live_1", status="running", total=2, completed=1),
        )
        done = _review_payload(
            review_id="rev_cli_4",
            status="completed",
            result="clean",
            findings=[],
            continuation=_cont_payload(run_id="run_live_1", status="completed", total=2, completed=2),
        )
        with respx.mock(base_url=BASE) as r:
            r.post("/reviews/rev_cli_4/continue").respond(
                202, json=_accepted_payload(review_id="rev_cli_4", run_id="run_live_1", poll_after_seconds=1)
            )
            r.get("/reviews/rev_cli_4").mock(
                side_effect=[httpx.Response(200, json=running), httpx.Response(200, json=done)]
            )
            res = self._invoke("review", "--continue", "rev_cli_4")
        assert res.exit_code == 0, res.output
        assert "rev_cli_4" in res.output

    def test_continue_flag_conflicts_exit_2(self, tmp_path: Any) -> None:
        draft = tmp_path / "draft.md"
        draft.write_text("Hello world.\n", encoding="utf-8")

        for args in (
            ("review", str(draft), "--continue", "rev_1", "--json"),
            ("review", "--continue", "rev_1", "--resume", "rev_1", "--json"),
            ("review", "--continue", "rev_1", "--run-id", "run_1", "--json"),
            ("review", "--continue", "rev_1", "--verifier", "fact", "--item-id", "itm_1", "--json"),
            ("review", "--continue", "rev_1", "--max-checks", "0", "--json"),
            ("review", "--continue", "rev_1", "--context", "ctx", "--json"),
            ("review", "--continue", "rev_1", "--language", "de", "--json"),
            ("review", "--continue", "rev_1", "--exclude-sources", "example.com", "--json"),
            ("review", "--continue", "rev_1", "--start-page", "1", "--json"),
            ("review", "--continue", "rev_1", "--max-assessments", "5", "--json"),
            ("review", str(draft), "--item-id", "itm_1", "--json"),
            ("review", str(draft), "--run-id", "run_1", "--json"),
            ("review", "--resume", "rev_1", "--run-id", "   ", "--json"),
        ):
            res = self._invoke(*args)
            assert res.exit_code == 2, args
