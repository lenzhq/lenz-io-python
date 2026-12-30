"""Canonical 2027-02-01 request bodies of public calls, pinned for idempotency stability."""

from __future__ import annotations

import inspect
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import respx
from conftest import AnyClient, make_client

from lenz_io import Lenz

pytestmark = pytest.mark.usefixtures("any_client")

BASE = "https://lenz.io/api/v1"
KEY = "pinned-key-1"
FIXTURES = Path(__file__).parent / "fixtures" / "contract"


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


REVIEW_DONE = _load("review_completed.json")
CHECK_DONE = _load("check_completed.json")


def _ordered(content: bytes) -> list[tuple[str, Any]]:
    return json.loads(content, object_pairs_hook=list)


@pytest.fixture()
def client() -> Iterator[Any]:
    with make_client(api_key="lenz_test_abc123") as c:
        yield c


@pytest.fixture()
def no_sleep(any_client: AnyClient) -> list[float]:
    return any_client.slept


class TestExtract:
    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            ({}, [("text", "Doc.")]),
            ({"language": "", "focus": "", "locate": None}, [("text", "Doc.")]),
            ({"locate": False}, [("text", "Doc."), ("locate", False)]),
            (
                {"language": "it", "focus": "figures", "locate": True, "context": "  ctx  "},
                [("text", "Doc."), ("context", "ctx"), ("language", "it"), ("focus", "figures"), ("locate", True)],
            ),
        ],
    )
    def test_extract(self, client: Lenz, kwargs: dict[str, Any], expected: list[Any]) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/extract").respond(200, json={"status": "ready", "statements": []})
            client.extract(text="Doc.", idempotency_key=KEY, **kwargs)
        assert _ordered(route.calls.last.request.content) == expected
        assert route.calls.last.request.headers["Idempotency-Key"] == KEY

    @pytest.mark.parametrize(
        ("kwargs", "present", "absent"),
        [
            ({}, [], ['name="language"', 'name="focus"', 'name="locate"']),
            ({"locate": False}, ['name="locate"\r\n\r\nfalse'], ['name="language"', 'name="focus"']),
            (
                {"language": "it", "focus": "figures", "locate": True},
                ['name="language"\r\n\r\nit', 'name="focus"\r\n\r\nfigures', 'name="locate"\r\n\r\ntrue'],
                [],
            ),
        ],
    )
    def test_extract_file(self, client: Lenz, kwargs: dict[str, Any], present: list[str], absent: list[str]) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/extract/file").respond(200, json={"status": "ready", "statements": []})
            client.extract_file(b"%PDF-1.4 doc", filename="doc.pdf", idempotency_key=KEY, **kwargs)
        raw = route.calls.last.request.content.decode("latin1")
        assert 'filename="doc.pdf"' in raw
        for part in present:
            assert part in raw
        for part in absent:
            assert part not in raw
        assert route.calls.last.request.headers["Idempotency-Key"] == KEY


_REVIEW_CASES: list[tuple[str, dict[str, Any], list[tuple[str, Any]]]] = [
    ("omitted", {}, [("text", "Draft."), ("visibility", "private")]),
    (
        "empty and false",
        {"suggest_edits": False, "language": "", "webhook_url": "", "visibility": ""},
        [("text", "Draft."), ("webhook_url", "")],
    ),
    (
        "set",
        {
            "max_checks": 15,
            "verifiers": ["fact", "citation"],
            "suggest_edits": True,
            "language": "nl",
            "webhook_url": "https://example.com/hook",
            "visibility": "unlisted",
        },
        [
            ("text", "Draft."),
            ("max_checks", 15),
            ("verifiers", ["fact", "citation"]),
            ("suggest_edits", True),
            ("language", "nl"),
            ("webhook_url", "https://example.com/hook"),
            ("visibility", "unlisted"),
        ],
    ),
]


class TestReview:
    @pytest.mark.parametrize(("label", "kwargs", "expected"), _REVIEW_CASES)
    def test_review(self, client: Lenz, label: str, kwargs: dict[str, Any], expected: list[Any]) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json={"review_id": REVIEW_DONE["review_id"], "status": "queued"})
            client.review("Draft.", idempotency_key=KEY, **kwargs)
        assert _ordered(route.calls.last.request.content) == expected
        assert route.calls.last.request.headers["Idempotency-Key"] == KEY

    @pytest.mark.parametrize(("label", "kwargs", "expected"), _REVIEW_CASES)
    def test_review_and_wait(
        self, client: Lenz, no_sleep: list[float], label: str, kwargs: dict[str, Any], expected: list[Any]
    ) -> None:
        rid = REVIEW_DONE["review_id"]
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json={"review_id": rid, "status": "queued"})
            r.get(f"/reviews/{rid}").respond(200, json=REVIEW_DONE)
            client.review_and_wait("Draft.", idempotency_key=KEY, **kwargs)
        assert _ordered(route.calls.last.request.content) == expected
        assert route.calls.last.request.headers["Idempotency-Key"] == KEY


class TestCheck:
    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            ({"statement": "A."}, [("verifier", "fact"), ("items", [[("statement", "A.")]])]),
            (
                {
                    "items": ["A."],
                    "verifier": "citation",
                    "suggest_edits": True,
                    "language": "de",
                    "webhook_url": "https://example.com/h",
                    "wait": False,
                },
                [
                    ("verifier", "citation"),
                    ("items", [[("statement", "A.")]]),
                    ("suggest_edits", True),
                    ("language", "de"),
                    ("webhook_url", "https://example.com/h"),
                    ("wait", False),
                ],
            ),
        ],
    )
    def test_check(self, client: Lenz, kwargs: dict[str, Any], expected: list[Any]) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/check").respond(200, json=CHECK_DONE)
            client.check(idempotency_key=KEY, **kwargs)
        assert _ordered(route.calls.last.request.content) == expected
        assert route.calls.last.request.headers["Idempotency-Key"] == KEY


class TestCancels:
    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("cancel_review", "/reviews/d6b2bd72/cancel", _load("cancel_review_cancelled.json")),
            ("cancel_check", "/checks/chk_1/cancel", {"check_id": "chk_1", "status": "cancelled", "findings": []}),
        ],
    )
    def test_no_body_no_key(self, client: Lenz, method: str, path: str, body: dict[str, Any]) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post(path).respond(200, json=body)
            getattr(client, method)(path.split("/")[2])
        request = route.calls.last.request
        assert request.content == b""
        assert "Idempotency-Key" not in request.headers


@pytest.mark.parametrize(
    ("outer", "inner", "own"),
    [
        ("review_and_wait", "review", {"text", "timeout", "on_update"}),
        ("review_file_and_wait", "review_file", {"file", "timeout", "on_update"}),
        ("continue_review_and_wait", "continue_review", {"review_id", "timeout", "on_update"}),
        ("check_and_wait", "check", {"statement", "timeout", "on_update", "wait"}),
    ],
)
def test_forwarded_options_are_listed(outer: str, inner: str, own: set[str]) -> None:
    outer_params = inspect.signature(getattr(Lenz, outer)).parameters
    inner_params = inspect.signature(getattr(Lenz, inner)).parameters
    assert not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in outer_params.values())
    forwarded = {n for n in inner_params if n != "self"} - own
    for name in forwarded:
        assert name in outer_params, name
        assert outer_params[name].kind is inspect.Parameter.KEYWORD_ONLY, name
        assert outer_params[name].default == inner_params[name].default, name


def test_unknown_option_is_type_error(client: Lenz) -> None:
    for call in (
        lambda: client.review_and_wait("Draft.", max_asessments=1),  # type: ignore[call-arg]
        lambda: client.check("A.", review_id="rev_1"),  # type: ignore[call-arg]
    ):
        with pytest.raises(TypeError):
            call()
