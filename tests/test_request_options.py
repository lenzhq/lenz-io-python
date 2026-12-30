"""Request options: ``timeout``, ``max_retries``, and ``extra_headers`` on every
canonical 2027-02-01 public method, plus ``Lenz.with_options`` / ``AsyncLenz.with_options``.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any

import httpx
import pytest
import respx
from conftest import make_client

import lenz_io
from lenz_io import NOT_GIVEN, Lenz, LenzAPIError, LenzUsageError
from lenz_io._core import CHECK_TIMEOUT, EXTRACT_TIMEOUT

pytestmark = pytest.mark.usefixtures("any_client")

BASE = "https://lenz.io/api/v1"
KEY = "lenz_test_abc123"
PINNED = "pinned-key-opts"
MARK = "X-Marker"
RID = "rev_1"
CID = "chk_1"

CALL = {"timeout", "max_retries", "extra_headers"}
PARITY: dict[str, str] = {
    "extract": "call",
    "extract_file": "call",
    "review": "call",
    "review_file": "call",
    "continue_review": "call",
    "get_review": "call",
    "list_reviews": "call",
    "iter_reviews": "call",
    "export_review": "call",
    "cancel_review": "call",
    "delete_review": "call",
    "check": "call",
    "list_checks": "call",
    "get_check": "call",
    "cancel_check": "call",
    "delete_check": "call",
    "list_certificates": "call",
    "get_certificate": "call",
    "usage": "call",
    "wait_for_review": "wait",
    "review_and_wait": "submit_wait",
    "review_file_and_wait": "submit_wait",
    "continue_review_and_wait": "submit_wait",
    "check_and_wait": "submit_wait",
    "with_options": "with_options",
    "close": "lifecycle",
}


def _public_methods() -> dict[str, Callable[..., Any]]:
    with Lenz(api_key=KEY) as client:
        return {name: val for name, val in inspect.getmembers(client) if not name.startswith("_") and callable(val)}


@pytest.mark.sync_only
def test_every_public_method_is_in_the_parity_map() -> None:
    assert sorted(_public_methods()) == sorted(PARITY)


@pytest.mark.sync_only
@pytest.mark.parametrize("name", sorted(PARITY))
def test_each_method_takes_expected_request_options(name: str) -> None:
    kind = PARITY[name]
    params = inspect.signature(_public_methods()[name]).parameters
    options = {n: p for n, p in params.items() if n in CALL}
    if kind == "lifecycle":
        assert options == {}
        return
    for p in options.values():
        assert p.kind is inspect.Parameter.KEYWORD_ONLY, (name, p.name)
    if kind == "call":
        assert set(options) == CALL
        assert all(p.default is None for p in options.values())
    elif kind == "wait":
        assert set(options) == {"timeout", "extra_headers"}
        assert options["extra_headers"].default is None
    elif kind == "submit_wait":
        assert set(options) == CALL
        assert isinstance(options["timeout"].default, float)
        assert options["max_retries"].default is None and options["extra_headers"].default is None
    else:
        assert kind == "with_options"
        assert set(options) == CALL
        assert options["timeout"].default is NOT_GIVEN
        assert options["max_retries"].default is NOT_GIVEN
        assert options["extra_headers"].default is None


_USAGE = {"plan": "pro"}
_EXTRACT = {"status": "ready", "statements": []}
_REVIEW_DONE = {"review_id": RID, "status": "completed", "result": "clean", "findings": []}
_REVIEW_RUN = {"review_id": RID, "status": "running", "poll_after_seconds": 5, "findings": []}
_CONT_ACC = {
    "review_id": RID,
    "continuation": {
        "run_id": "run_1",
        "status": "queued",
        "progress": {"total": 1, "completed": 0, "failed": 0, "remaining": 1},
    },
    "poll_after_seconds": 3,
}
_CONT_DONE = {
    **_REVIEW_DONE,
    "continuation": {
        "run_id": "run_1",
        "status": "completed",
        "progress": {"total": 1, "completed": 1, "failed": 0, "remaining": 0},
    },
}
_CHECK_DONE = {"check_id": CID, "status": "completed", "verifier": "fact", "result": "clean", "findings": []}
_CHECK_QUEUED = {"check_id": CID, "status": "queued", "verifier": "fact", "poll_after_seconds": 5, "findings": []}
_LIST_PAGE = {"items": [{"review_id": RID, "status": "completed"}], "total": 1, "page": 1, "page_size": 20}
_S503 = httpx.Response(503, json={"detail": "busy"})


def _script_routes(r: respx.Router) -> None:
    r.post("/extract").mock(side_effect=[_S503, httpx.Response(200, json=_EXTRACT)])
    r.post("/extract/file").mock(side_effect=[_S503, httpx.Response(200, json=_EXTRACT)])
    r.post("/review").mock(side_effect=[_S503, httpx.Response(202, json={"review_id": RID, "status": "queued"})])
    r.post("/review/file").mock(side_effect=[_S503, httpx.Response(202, json={"review_id": RID, "status": "queued"})])
    r.post(f"/reviews/{RID}/continue").mock(side_effect=[_S503, httpx.Response(202, json=_CONT_ACC)])
    r.get(f"/reviews/{RID}").mock(side_effect=[_S503, httpx.Response(200, json=_CONT_DONE)])
    r.get("/reviews").mock(side_effect=[_S503, httpx.Response(200, json=_LIST_PAGE)])
    r.get(f"/reviews/{RID}/export").mock(
        side_effect=[
            _S503,
            httpx.Response(
                200,
                content=b"PK\x03\x04fake",
                headers={"Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
            ),
        ]
    )
    r.post(f"/reviews/{RID}/cancel").mock(
        side_effect=[_S503, httpx.Response(200, json={**_REVIEW_DONE, "status": "cancelled"})]
    )
    r.delete(f"/reviews/{RID}").mock(side_effect=[_S503, httpx.Response(200, json={"ok": True})])
    r.post("/check").mock(side_effect=[_S503, httpx.Response(202, json=_CHECK_QUEUED)])
    r.get("/checks").mock(
        side_effect=[_S503, httpx.Response(200, json={"items": [], "total": 0, "page": 1, "page_size": 20})]
    )
    r.get(f"/checks/{CID}").mock(side_effect=[_S503, httpx.Response(200, json=_CHECK_DONE)])
    r.post(f"/checks/{CID}/cancel").mock(
        side_effect=[_S503, httpx.Response(200, json={**_CHECK_DONE, "status": "cancelled"})]
    )
    r.delete(f"/checks/{CID}").mock(side_effect=[_S503, httpx.Response(200, json={"ok": True})])
    r.get("/certificates").mock(
        side_effect=[_S503, httpx.Response(200, json={"items": [], "total": 0, "page": 1, "page_size": 20})]
    )
    r.get("/certificates/cert_1").mock(side_effect=[_S503, httpx.Response(200, json={"certificate_id": "cert_1"})])
    r.get("/me/usage").mock(side_effect=[_S503, httpx.Response(200, json=_USAGE)])


CALLS: dict[str, Callable[[Any, dict[str, Any]], Any]] = {
    "extract": lambda c, o: c.extract(text="Doc.", idempotency_key=PINNED, **o),
    "extract_file": lambda c, o: c.extract_file(b"PK\x03\x04fake", filename="doc.docx", idempotency_key=PINNED, **o),
    "review": lambda c, o: c.review("Draft.", idempotency_key=PINNED, **o),
    "review_file": lambda c, o: c.review_file(b"PK\x03\x04fake", filename="doc.docx", idempotency_key=PINNED, **o),
    "continue_review": lambda c, o: c.continue_review(RID, idempotency_key=PINNED, **o),
    "get_review": lambda c, o: c.get_review(RID, **o),
    "list_reviews": lambda c, o: c.list_reviews(page=1, **o),
    "iter_reviews": lambda c, o: list(c.iter_reviews(**o)),
    "export_review": lambda c, o: c.export_review(RID, **o),
    "cancel_review": lambda c, o: c.cancel_review(RID, **o),
    "delete_review": lambda c, o: c.delete_review(RID, **o),
    "check": lambda c, o: c.check("A.", idempotency_key=PINNED, **o),
    "list_checks": lambda c, o: c.list_checks(page=1, **o),
    "get_check": lambda c, o: c.get_check(CID, **o),
    "cancel_check": lambda c, o: c.cancel_check(CID, **o),
    "delete_check": lambda c, o: c.delete_check(CID, **o),
    "list_certificates": lambda c, o: c.list_certificates(page=1, **o),
    "get_certificate": lambda c, o: c.get_certificate("cert_1", **o),
    "usage": lambda c, o: c.usage(**o),
    "wait_for_review": lambda c, o: c.wait_for_review(RID, **o),
    "review_and_wait": lambda c, o: c.review_and_wait("Draft.", idempotency_key=PINNED, **o),
    "review_file_and_wait": lambda c, o: c.review_file_and_wait(
        b"PK\x03\x04fake", filename="doc.docx", idempotency_key=PINNED, **o
    ),
    "continue_review_and_wait": lambda c, o: c.continue_review_and_wait(RID, idempotency_key=PINNED, **o),
    "check_and_wait": lambda c, o: c.check_and_wait("A.", idempotency_key=PINNED, **o),
}


@pytest.fixture()
def clock(any_client: Any) -> list[float]:
    return any_client.install_clock([0.0])  # type: ignore[no-any-return]


@pytest.mark.parametrize("name", sorted(CALLS))
def test_extra_headers_and_with_options_reach_every_request(name: str, clock: list[float]) -> None:
    kind = PARITY[name]
    opts: dict[str, Any] = {"extra_headers": {MARK: "call-hdr"}}
    if kind in ("call", "submit_wait"):
        opts["max_retries"] = 2
    if kind == "call":
        opts["timeout"] = 7

    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        _script_routes(r)
        with make_client(api_key=KEY) as client:
            CALLS[name](client, opts)
        assert len(r.calls) >= 2
        for call in r.calls:
            assert call.request.headers.get(MARK) == "call-hdr"
            if kind == "call":
                assert call.request.extensions["timeout"]["read"] == 7

    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        _script_routes(r)
        with make_client(api_key=KEY) as root:
            copy = root.with_options(extra_headers={MARK: "copy-hdr"}, max_retries=2)
            CALLS[name](copy, {})
        assert len(r.calls) >= 2
        for call in r.calls:
            assert call.request.headers.get(MARK) == "copy-hdr"


@pytest.mark.parametrize("name", sorted(n for n in CALLS if PARITY[n] != "wait"))
def test_max_retries_zero_sends_one_request_and_fails(name: str, clock: list[float]) -> None:
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        _script_routes(r)
        with make_client(api_key=KEY) as client, pytest.raises(LenzAPIError):
            CALLS[name](client, {"max_retries": 0})
        assert len(r.calls) == 1


def test_timeout_precedence_and_extract_check_floors() -> None:
    with respx.mock(base_url=BASE) as r:
        u = r.get("/me/usage").respond(200, json=_USAGE)
        e = r.post("/extract").respond(200, json=_EXTRACT)
        ch = r.post("/check").respond(200, json=_CHECK_DONE)
        with make_client(api_key=KEY, timeout=15.0) as client:
            client.usage()
            assert u.calls.last.request.extensions["timeout"]["read"] == 15.0

            client.extract(text="Doc.")
            assert e.calls.last.request.extensions["timeout"]["read"] == EXTRACT_TIMEOUT

            client.extract(text="Doc.", timeout=5.0)
            assert e.calls.last.request.extensions["timeout"]["read"] == 5.0

            client.with_options(timeout=20.0).extract(text="Doc.")
            assert e.calls.last.request.extensions["timeout"]["read"] == 20.0

            client.check("A.")
            assert ch.calls.last.request.extensions["timeout"]["read"] == CHECK_TIMEOUT

            client.with_options(timeout=25.0).check("A.")
            assert ch.calls.last.request.extensions["timeout"]["read"] == 25.0


def test_header_merging_removal_and_reserved_rejection() -> None:
    with respx.mock(base_url=BASE) as r:
        route = r.get("/me/usage").respond(200, json=_USAGE)
        with make_client(api_key=KEY) as root:
            copy = root.with_options(extra_headers={"X-A": "1", "X-B": "2"})
            copy.usage(extra_headers={"X-A": None, "X-B": "override", "X-C": "3"})
            req = route.calls.last.request
            assert "X-A" not in req.headers
            assert req.headers["X-B"] == "override"
            assert req.headers["X-C"] == "3"

            for reserved in ("Authorization", "X-Lenz-API-Version", "Idempotency-Key", "Content-Type"):
                with pytest.raises(LenzUsageError) as exc:
                    root.usage(extra_headers={reserved: "x"})
                assert exc.value.code == "invalid_header"


def test_copy_close_does_not_close_root_and_rejects_bad_options() -> None:
    with respx.mock(base_url=BASE) as r:
        r.get("/me/usage").respond(200, json=_USAGE)
        with make_client(api_key=KEY) as root:
            with root.with_options(timeout=5) as copy:
                copy.usage()
            # Root pool is still open and usable.
            root.usage()

            for bad_timeout in (0, -1, float("nan"), float("inf"), True, "5"):
                with pytest.raises(LenzUsageError):
                    root.with_options(timeout=bad_timeout)  # type: ignore[arg-type]

            for bad_retries in (-1, True, 1.5, "2"):
                with pytest.raises(LenzUsageError):
                    root.with_options(max_retries=bad_retries)  # type: ignore[arg-type]

    assert isinstance(NOT_GIVEN, lenz_io.NotGiven)
