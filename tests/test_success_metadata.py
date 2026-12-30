"""Response metadata, ``settled_by_conflict``, ``LenzUsageError`` codes/params,
``LenzInvalidKeyError``, and ``LenzInvalidResponseError`` on both clients.
"""

from __future__ import annotations

import pickle
import typing
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import respx
from conftest import make_client
from pydantic import ValidationError

import lenz_io
from lenz_io import (
    Check,
    LenzApiVersionError,
    LenzAuthError,
    LenzError,
    LenzInvalidKeyError,
    LenzInvalidResponseError,
    LenzQuotaExceededError,
    LenzTimeoutError,
    LenzUsageError,
    LenzWebhooks,
    ReviewStarted,
    parse_webhook,
)
from lenz_io._polling import _job_of, _unreadable_end
from lenz_io.errors import USAGE_ERROR_CODES, ResponseHeaders
from lenz_io.webhooks import verify_signature

pytestmark = pytest.mark.usefixtures("any_client")

BASE = "https://lenz.io/api/v1"
KEY = "lenz_test_abc123"
_CHECK_BODY = {
    "check_id": "chk_1",
    "verifier": "fact",
    "status": "completed",
    "result": "clean",
    "findings": [
        {
            "index": 0,
            "verifier": "fact",
            "status": "completed",
            "triage": "ok",
            "statement": "A.",
            "verdict": "Supported",
            "confidence": "high",
        }
    ],
}


@pytest.fixture()
def client() -> Iterator[Any]:
    with make_client(api_key=KEY, max_retries=0) as c:
        yield c


@pytest.fixture()
def clock(any_client: Any) -> list[float]:
    return any_client.install_clock([0.0])  # type: ignore[no-any-return]


# ── 1. http_status and headers ────────────────────────────────────────────


def test_result_carries_status_and_headers_on_top_level_only(client: Any) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/check").respond(200, json=_CHECK_BODY, headers={"X-Request-ID": "req_1"})
        out = client.check("A.")
    assert out.http_status == 200
    assert isinstance(out.headers, ResponseHeaders)
    assert out.headers["x-request-id"] == "req_1"
    assert out.headers["X-REQUEST-ID"] == "req_1"
    assert out.findings[0].http_status is None
    assert out.findings[0].headers is None
    assert "http_status" not in out.model_dump()
    assert "headers" not in out.model_dump()
    assert type(out.raw) is dict and out.raw == _CHECK_BODY


def test_receipt_reports_202_and_headers(client: Any) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(
            202,
            json={"review_id": "rev_1", "status": "queued"},
            headers={"Location": "/api/v1/reviews/rev_1", "Retry-After": "5"},
        )
        started = client.review("Draft.")
    assert started.http_status == 202
    assert started.headers["location"] == "/api/v1/reviews/rev_1"
    assert started.headers["retry-after"] == "5"


def test_metadata_survives_pickling_and_copying_and_value_equality(client: Any) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/check").respond(200, json=_CHECK_BODY, headers={"X-Request-ID": "req_a"})
        first = client.check("A.")
        r.post("/check").respond(200, json=_CHECK_BODY, headers={"X-Request-ID": "req_b"})
        second = client.check("A.")

    again = pickle.loads(pickle.dumps(first))
    assert again.http_status == 200
    assert again.headers["x-request-id"] == "req_a"
    assert first.model_copy(deep=True).http_status == 200
    assert first == second
    assert first == Check.model_validate(_CHECK_BODY)
    assert Check.model_validate(_CHECK_BODY).http_status == 0
    assert Check.model_validate(_CHECK_BODY).headers == ResponseHeaders()


# ── 2. settled_by_conflict ────────────────────────────────────────────────


def test_409_naming_review_is_settled_by_conflict(client: Any) -> None:
    conflict = {"detail": "in flight", "code": "idempotency_conflict", "review_id": "j9"}
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(409, json=conflict, headers={"X-Request-ID": "req_409"})
        started = client.review("Draft.", idempotency_key="pinned")
    assert started.settled_by_conflict is True
    assert started.http_status == 409
    assert started.headers["x-request-id"] == "req_409"
    assert started.raw == conflict
    assert "settled_by_conflict" not in started.model_dump()

    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(202, json={"review_id": "j9", "status": "queued"})
        receipt = client.review("Draft.", idempotency_key="pinned")
    assert receipt.settled_by_conflict is False
    assert receipt.http_status == 202
    assert ReviewStarted(review_id="r").settled_by_conflict is False


# ── 3. LenzUsageError.code and .param ─────────────────────────────────────


_USAGE: list[tuple[str, Callable[[Any], Any], str, str | None]] = [
    ("blank review", lambda c: c.review(" "), "blank_input", "text"),
    ("blank check", lambda c: c.check("  "), "blank_input", "statement"),
    ("blank extract", lambda c: c.extract(text=" "), "blank_input", "text"),
    ("blank item", lambda c: c.check(items=["A.", "B.", " "]), "blank_item", "items[2]"),
    ("empty list", lambda c: c.check(items=[]), "empty_list", "items"),
    ("both forms", lambda c: c.check("A.", items=["B."]), "conflicting_input", "items"),
    ("page size", lambda c: c.list_reviews(page_size=0), "invalid_page_size", "page_size"),
    ("page", lambda c: next(iter(c.iter_reviews(page=0))), "invalid_page", "page"),
    ("empty id", lambda c: c.get_check(""), "invalid_id", "check_id"),
    ("dots id", lambda c: c.get_review(".."), "invalid_id", "review_id"),
    ("surrogate id", lambda c: c.get_review("\ud800"), "invalid_id", "review_id"),
    ("reserved header", lambda c: c.usage(extra_headers={"Authorization": "x"}), "invalid_header", "extra_headers"),
    ("header value", lambda c: c.usage(extra_headers={"X-A": "a\nb"}), "invalid_header", "extra_headers"),
    ("user agent", lambda c: make_client(api_key=KEY, user_agent="a\nb"), "invalid_header", "user_agent"),
    ("call timeout", lambda c: c.usage(timeout=-1), "invalid_option", "timeout"),
    ("call retries", lambda c: c.usage(max_retries=-1), "invalid_option", "max_retries"),
    ("copy timeout", lambda c: c.with_options(timeout=0), "invalid_option", "timeout"),
    ("copy key", lambda c: c.with_options(api_key=5), "invalid_option", "api_key"),
    ("ctor retries", lambda c: make_client(api_key=KEY, max_retries=-1), "invalid_option", "max_retries"),
    ("bad verifier", lambda c: c.check("A.", verifier="math"), "invalid_argument", "verifier"),
    ("bad triage", lambda c: c.get_review("r1", triage="fix"), "invalid_argument", "triage"),
]


@pytest.mark.parametrize(("case", "call", "code", "param"), _USAGE, ids=[u[0] for u in _USAGE])
def test_usage_error_names_code_and_param(
    client: Any, case: str, call: Callable[[Any], Any], code: str, param: str | None
) -> None:
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        with pytest.raises(LenzUsageError) as ei:
            call(client)
        assert not r.calls
    assert ei.value.code == code
    assert ei.value.param == param
    assert code in USAGE_ERROR_CODES
    assert isinstance(ei.value, ValueError)
    assert not isinstance(ei.value, LenzError)


def test_usage_error_pickles_and_webhook_errors_carry_codes(client: Any) -> None:
    with pytest.raises(LenzUsageError) as ei:
        client.check(items=["A.", " "])
    again = pickle.loads(pickle.dumps(ei.value))
    assert (str(again), again.code, again.param) == (str(ei.value), "blank_item", "items[1]")
    assert (LenzUsageError("Something.").code, LenzUsageError("Something.").param) == ("invalid_argument", None)

    with pytest.raises(LenzUsageError) as e1:
        LenzWebhooks(secret="")
    assert (e1.value.code, e1.value.param) == ("invalid_option", "secret")
    with pytest.raises(LenzUsageError) as e2:
        verify_signature(b"{}", "sha256=deadbeef", "")
    assert (e2.value.code, e2.value.param) == ("invalid_argument", "secret")
    with pytest.raises(LenzUsageError) as e3:
        parse_webhook(b"[]")
    assert (e3.value.code, e3.value.param) == ("invalid_argument", "body")


# ── 4. LenzInvalidKeyError ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "make_fn", [lambda: make_client(api_key="lenz_a b"), lambda: make_client().with_options(api_key="lenz_é")]
)
def test_unsendable_key_raises_invalid_key_error(make_fn: Callable[[], Any]) -> None:
    with pytest.raises(LenzInvalidKeyError) as ei:
        make_fn()
    assert isinstance(ei.value, LenzAuthError)
    assert ei.value.status_code == 0 and ei.value.retryable is None


def test_whitespace_around_key_is_dropped_silently(recwarn: pytest.WarningsRecorder) -> None:
    with make_client(api_key=" \t" + KEY + "\n") as c, respx.mock(base_url=BASE) as r:
        route = r.get("/me/usage").respond(200, json={"plan": "free"})
        c.usage()
    assert route.calls.last.request.headers["Authorization"] == f"Bearer {KEY}"
    assert not recwarn.list


# ── 5. unreadable fields & polls ──────────────────────────────────────────


@pytest.mark.parametrize("body", [{"findings": "x"}, {"findings": [42]}])
def test_field_of_wrong_type_is_invalid_response(client: Any, body: dict[str, Any]) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/check").respond(200, json=body, headers={"X-Request-ID": "req_bad"})
        with pytest.raises(LenzInvalidResponseError) as ei:
            client.check("A.", idempotency_key="k")
    err = ei.value
    assert (err.status_code, err.request_id, err.body, err.idempotency_key) == (200, "req_bad", body, "k")
    assert isinstance(err.__cause__, ValidationError)
    assert "findings" in err.message
    assert "pip install -U lenz-io" in err.fix


def test_unreadable_ended_review_raises_at_once_and_running_retries(client: Any, clock: list[float]) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(202, json={"review_id": "r1", "status": "queued"})
        route = r.get("/reviews/r1").respond(200, json={"review_id": "r1", "status": "completed", "findings": [42]})
        with pytest.raises(LenzInvalidResponseError):
            client.review_and_wait("Draft.", timeout=300)
    assert route.call_count == 1

    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(202, json={"review_id": "r1", "status": "queued"})
        route2 = r.get("/reviews/r1").respond(200, json={"review_id": "r1", "status": "running", "findings": [42]})
        with pytest.raises(LenzTimeoutError) as ei:
            client.review_and_wait("Draft.", timeout=30)
    assert route2.call_count > 1
    assert isinstance(ei.value.__cause__, LenzInvalidResponseError)
    assert ei.value.message.endswith("; the last poll's answer could not be read")


def test_cancel_with_wrong_job_id_raises_invalid_response(client: Any) -> None:
    for call, path in (
        (lambda c: c.cancel_review("r1"), "/reviews/r1/cancel"),
        (lambda c: c.cancel_check("c1"), "/checks/c1/cancel"),
    ):
        other = {"review_id": "other", "check_id": "other", "status": "cancelled"}
        with respx.mock(base_url=BASE) as r:
            r.post(path).respond(200, json=other, headers={"X-Request-ID": "req_c"})
            with pytest.raises(LenzInvalidResponseError) as ei:
                call(client)
        assert (ei.value.status_code, ei.value.request_id, ei.value.body) == (200, "req_c", other)


def test_wait_budget_non_finite_rejected(client: Any) -> None:
    for bad in (float("nan"), float("inf"), float("-inf"), "5", True):
        for call in (
            lambda c, t: c.review_and_wait("Draft.", timeout=t),
            lambda c, t: c.check_and_wait("A.", timeout=t),
        ):
            with pytest.raises(LenzUsageError) as ei:
                call(client, bad)
            assert (ei.value.code, ei.value.param) == ("invalid_option", "timeout")


def test_unreadable_end_helper_and_error_pickling() -> None:
    err = LenzInvalidResponseError(message="m", status_code=200, body={"review_id": "r2", "status": "completed"})
    assert _job_of("/reviews/r1") == ("review_id", "r1")
    assert not _unreadable_end(err, ("completed",), ("review_id", "r1"))
    err.body = {"review_id": "r1", "status": "completed"}
    assert _unreadable_end(err, ("completed",), ("review_id", "r1"))

    for exc in (
        LenzInvalidKeyError(message="m", cause="c", status_code=0),
        LenzInvalidResponseError(message="m", status_code=200, body={"a": 1}, body_text="t"),
        LenzTimeoutError(message="m"),
        LenzQuotaExceededError(message="m", status_code=402, remaining=3),
        LenzApiVersionError(served_version="2026-10-11", expected_version="2027-02-01", status_code=200),
    ):
        again = pickle.loads(pickle.dumps(exc))
        assert type(again) is type(exc) and str(again) == str(exc)

    assert lenz_io.USAGE_ERROR_CODES == USAGE_ERROR_CODES
    assert typing.get_args(lenz_io.UsageErrorCode) == USAGE_ERROR_CODES
