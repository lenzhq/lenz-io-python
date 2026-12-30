"""Usage validation sentences, ``Result`` base invariants, and ``LenzMissingKeyError``
on both sync and async clients.
"""

from __future__ import annotations

import pickle
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import respx
from conftest import make_client

from lenz_io import (
    Check,
    ExtractedClaims,
    LenzAuthError,
    LenzInvalidKeyError,
    LenzMissingKeyError,
    LenzUsageError,
    Result,
    ReviewFull,
    ReviewStarted,
)
from lenz_io.errors import ResponseHeaders

pytestmark = pytest.mark.usefixtures("any_client")

BASE = "https://lenz.io/api/v1"
KEY = "lenz_test_abc123"


@pytest.fixture()
def client() -> Iterator[Any]:
    with make_client(api_key=KEY, max_retries=0) as c:
        yield c


_REFUSED: list[tuple[str, Callable[[Any], Any], str, str]] = [
    ("review_blank", lambda c: c.review("  "), "blank_input", "text"),
    ("review_and_wait_blank", lambda c: c.review_and_wait(""), "blank_input", "text"),
    ("extract_blank", lambda c: c.extract(text="   "), "blank_input", "text"),
    ("check_blank", lambda c: c.check("   "), "blank_input", "statement"),
    ("check_empty_list", lambda c: c.check(items=[]), "empty_list", "items"),
    ("check_blank_item", lambda c: c.check(items=["A.", " "]), "blank_item", "items[1]"),
    ("check_both", lambda c: c.check("A.", items=["B."]), "conflicting_input", "items"),
]


@pytest.mark.parametrize(("name", "call", "code", "param"), _REFUSED, ids=[r[0] for r in _REFUSED])
def test_blank_and_conflicting_inputs_refused_before_network(
    client: Any, name: str, call: Callable[[Any], Any], code: str, param: str
) -> None:
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        with pytest.raises(LenzUsageError) as ei:
            call(client)
        assert r.calls.call_count == 0
    assert ei.value.code == code
    assert ei.value.param == param


def test_every_top_level_result_is_a_result(client: Any) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(
            202, json={"review_id": "r1", "status": "queued"}, headers={"Location": "/api/v1/reviews/r1"}
        )
        r.get("/reviews/r1").respond(200, json={"review_id": "r1", "status": "completed", "findings": []})
        r.post("/check").respond(200, json={"check_id": "c1", "status": "completed", "findings": []})
        r.post("/extract").respond(200, json={"status": "ready", "statements": [{"statement": "A."}]})
        r.get("/me/usage").respond(200, json={"plan": "pro"})

        results = [
            client.review("Draft."),
            client.get_review("r1"),
            client.check("A."),
            client.extract(text="Text."),
            client.usage(),
        ]
    for out in results:
        assert isinstance(out, Result)
        assert type(out.http_status) is int
        assert isinstance(out.headers, ResponseHeaders)
    assert results[0].http_status == 202
    assert results[0].headers["location"] == "/api/v1/reviews/r1"
    # Nested items are not Result
    assert not isinstance(results[3].statements[0], Result)
    assert results[3].statements[0].http_status is None
    assert results[3].statements[0].headers is None


def test_result_not_from_network_has_zero_and_empty_headers() -> None:
    for model in (
        ReviewStarted.model_validate({"review_id": "r1"}),
        ReviewFull.model_validate({"review_id": "r1"}),
        Check.model_validate({"check_id": "c1"}),
        ExtractedClaims.model_validate({"status": "ready", "statements": []}),
    ):
        assert model.http_status == 0
        assert model.headers == ResponseHeaders()
        assert len(model.headers) == 0


def test_call_with_no_key_raises_missing_key_before_sending(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LENZ_API_KEY", raising=False)
    with make_client(api_key=None) as keyless, respx.mock(base_url=BASE, assert_all_called=False) as r:
        with pytest.raises(LenzMissingKeyError) as ei:
            keyless.usage()
        assert r.calls.call_count == 0
    err = ei.value
    assert isinstance(err, LenzAuthError)
    assert not isinstance(err, LenzInvalidKeyError)
    assert err.status_code == 0 and err.retryable is None
    assert type(pickle.loads(pickle.dumps(err))) is LenzMissingKeyError


def test_copy_with_empty_key_raises_missing_key(client: Any) -> None:
    with pytest.raises(LenzMissingKeyError):
        client.with_options(api_key="  ").usage()
