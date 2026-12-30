"""Cancelled reviews, checks, and webhooks are terminal immediately."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx
from conftest import AnyClient, make_client

from lenz_io import (
    CheckEvent,
    CheckFailed,
    Lenz,
    ReviewEvent,
    ReviewFailed,
    ReviewFull,
    WebhookEvent,
    parse_webhook,
)

pytestmark = pytest.mark.usefixtures("any_client")


@pytest.fixture()
def client() -> Iterator[Any]:
    with make_client(api_key="lenz_test_abc123") as c:
        yield c


@pytest.fixture()
def slept(any_client: AnyClient) -> list[float]:
    return any_client.slept


BASE = "https://lenz.io/api/v1"

_CANCELLED_REVIEW = {
    "review_id": "rev_can1",
    "status": "cancelled",
    "result": "incomplete",
    "created_at": "2027-02-01T10:00:00Z",
    "completed_at": "2027-02-01T10:00:30Z",
    "language": "en",
    "credits": {"charged": 1},
    "findings": [],
    "warnings": [],
    "failure": None,
}

_CANCELLED_CHECK = {
    "check_id": "chk_can1",
    "verifier": "fact",
    "status": "cancelled",
    "result": "incomplete",
    "created_at": "2027-02-01T10:00:00Z",
    "completed_at": "2027-02-01T10:00:10Z",
    "language": "en",
    "credits": {"charged": 0},
    "findings": [],
    "warnings": [],
    "failure": None,
}


class TestCancelledJobs:
    def test_get_review_returns_cancelled_without_raising(self, client: Lenz) -> None:
        with respx.mock(base_url=BASE) as r:
            r.get("/reviews/rev_can1").respond(200, json=_CANCELLED_REVIEW)
            review = client.get_review("rev_can1")
        assert isinstance(review, ReviewFull)
        assert review.status == "cancelled" and review.result == "incomplete"
        assert review.failure is None

    def test_review_and_wait_raises_on_cancelled(self, client: Lenz, slept: list[float]) -> None:
        running = {
            **_CANCELLED_REVIEW,
            "status": "running",
            "result": None,
            "completed_at": None,
            "poll_after_seconds": 5,
        }
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json={"review_id": "rev_can1", "status": "queued"})
            poll = r.get("/reviews/rev_can1")
            poll.side_effect = [httpx.Response(200, json=running), httpx.Response(200, json=_CANCELLED_REVIEW)]
            with pytest.raises(ReviewFailed) as ei:
                client.review_and_wait("draft", timeout=300)
        err = ei.value
        assert poll.call_count == 2
        assert (err.failure_class, err.retryable, err.error_code) == ("cancelled", False, "cancelled")
        assert err.review_id == "rev_can1" and err.review is not None and err.review.status == "cancelled"

    def test_check_and_wait_raises_on_cancelled(self, client: Lenz, slept: list[float]) -> None:
        running = {
            **_CANCELLED_CHECK,
            "status": "running",
            "result": None,
            "completed_at": None,
            "poll_after_seconds": 5,
        }
        with respx.mock(base_url=BASE) as r:
            r.post("/check").respond(202, json={"check_id": "chk_can1", "status": "queued", "findings": []})
            poll = r.get("/checks/chk_can1")
            poll.side_effect = [httpx.Response(200, json=running), httpx.Response(200, json=_CANCELLED_CHECK)]
            with pytest.raises(CheckFailed) as ei:
                client.check_and_wait(items=["Earth is flat."], timeout=300)
        err = ei.value
        assert poll.call_count == 2
        assert (err.failure_class, err.retryable, err.error_code) == ("cancelled", False, "cancelled")
        assert err.check_id == "chk_can1" and err.check is not None and err.check.status == "cancelled"


class TestCancelledWebhooks:
    def test_review_cancelled(self) -> None:
        raw = {
            "event": "review.cancelled",
            "event_id": "evt_rc1",
            "review_id": "rev_can1",
            "status": "cancelled",
            "review": _CANCELLED_REVIEW,
        }
        event = parse_webhook(raw)
        assert isinstance(event, ReviewEvent)
        assert (event.event, event.status, event.review_id, event.event_id) == (
            "review.cancelled",
            "cancelled",
            "rev_can1",
            "evt_rc1",
        )
        assert event.review is not None and event.review.status == "cancelled"

    def test_check_cancelled(self) -> None:
        raw = {
            "event": "check.cancelled",
            "event_id": "evt_cc1",
            "check_id": "chk_can1",
            "status": "cancelled",
            "check": _CANCELLED_CHECK,
        }
        event = parse_webhook(raw)
        assert isinstance(event, CheckEvent)
        assert (event.event, event.status, event.check_id, event.event_id) == (
            "check.cancelled",
            "cancelled",
            "chk_can1",
            "evt_cc1",
        )
        assert event.check is not None and event.check.status == "cancelled"

    def test_unknown_event_parses_generically(self) -> None:
        event = parse_webhook({"event": "review.future", "status": "unknown"})
        assert type(event) is WebhookEvent
        assert event.event == "review.future"


def test_cli_review_resume_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from lenz_io.cli.app import app

    monkeypatch.setenv("LENZ_API_KEY", "lenz_" + "0" * 32)
    with respx.mock(base_url=BASE) as r:
        r.get("/reviews/rev_can1").respond(200, json=_CANCELLED_REVIEW)
        result = CliRunner().invoke(app, ["review", "--resume", "rev_can1"])
    assert json.loads(result.stdout)["status"] == "cancelled"
    assert result.exit_code == 2
