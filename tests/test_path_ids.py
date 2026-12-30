"""An id goes into the URL path as ONE percent-encoded segment across all canonical endpoints."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import httpx
import pytest
import respx
from conftest import make_client

from lenz_io import Lenz

pytestmark = pytest.mark.usefixtures("any_client")

HOSTILE = [
    "../checks/c1",
    "a#x",
    "batch?",
    "a/b",
    "a b",
    "ünï/ç",
    "%2e%2e",
    "a%2Fb",
    "x?y=1#z",
    "\\..\\",
    "a;b",
]

CALLS: list[tuple[str, Callable[[Lenz, str], Any], str, str]] = [
    ("get_review", lambda c, i: c.get_review(i), "GET", "/reviews/{}"),
    ("continue_review", lambda c, i: c.continue_review(i, idempotency=False), "POST", "/reviews/{}/continue"),
    ("export_review", lambda c, i: c.export_review(i), "GET", "/reviews/{}/export"),
    ("cancel_review", lambda c, i: c.cancel_review(i), "POST", "/reviews/{}/cancel"),
    ("delete_review", lambda c, i: c.delete_review(i), "DELETE", "/reviews/{}"),
    ("wait_for_review", lambda c, i: c.wait_for_review(i, timeout=0), "GET", "/reviews/{}"),
    ("get_check", lambda c, i: c.get_check(i), "GET", "/checks/{}"),
    ("cancel_check", lambda c, i: c.cancel_check(i), "POST", "/checks/{}/cancel"),
    ("delete_check", lambda c, i: c.delete_check(i), "DELETE", "/checks/{}"),
    ("get_certificate", lambda c, i: c.get_certificate(i), "GET", "/certificates/{}"),
]
IDS = [c[0] for c in CALLS]


def _send(call: Callable[[Lenz, str], Any], ident: str) -> list[httpx.Request]:
    with (
        make_client(api_key="lenz_test_abc123", max_retries=0) as client,
        respx.mock(assert_all_called=False) as router,
    ):
        router.route().respond(200, json={})
        try:
            call(client, ident)
        except Exception:
            pass
        return [c.request for c in router.calls]


@pytest.mark.parametrize("ident", HOSTILE)
@pytest.mark.parametrize(("label", "call", "method", "template"), CALLS, ids=IDS)
def test_hostile_id_stays_one_segment(
    label: str, call: Callable[[Lenz, str], Any], method: str, template: str, ident: str
) -> None:
    requests = _send(call, ident)
    assert requests, label
    for request in requests:
        assert request.method == method
        assert request.url.raw_path.split(b"?")[0] == ("/api/v1" + template.format(quote(ident, safe=""))).encode()
        assert request.url.fragment == ""


@pytest.mark.parametrize("ident", ["", ".", ".."])
@pytest.mark.parametrize(("label", "call", "method", "template"), CALLS, ids=IDS)
def test_empty_or_dot_id_refused_before_network(
    label: str, call: Callable[[Lenz, str], Any], method: str, template: str, ident: str
) -> None:
    with (
        make_client(api_key="lenz_test_abc123", max_retries=0) as client,
        respx.mock(assert_all_called=False) as router,
    ):
        router.route().respond(200, json={})
        with pytest.raises(ValueError):
            call(client, ident)
        assert router.calls.call_count == 0


@pytest.mark.parametrize(
    ("label", "call", "method", "template"),
    [c for c in CALLS if c[0] != "wait_for_review"],
    ids=[i for i in IDS if i != "wait_for_review"],
)
def test_ordinary_id_unchanged(label: str, call: Callable[[Lenz, str], Any], method: str, template: str) -> None:
    for ident in ("d6b2bd72", "3f2a9c1e5b7d4a608c1d2e3f4a5b6c7d", "rev_abc-123.v2~x"):
        requests = _send(call, ident)
        assert requests[0].url.raw_path.split(b"?")[0] == ("/api/v1" + template.format(ident)).encode()


def test_dotted_id_not_all_dots_allowed() -> None:
    requests = _send(lambda c, i: c.get_review(i), "a..b")
    assert requests[0].url.raw_path == b"/api/v1/reviews/a..b"
