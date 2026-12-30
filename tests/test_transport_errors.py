"""Transport error classification and retry behavior on both sync and async clients."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx
from conftest import AnyClient, make_client

from lenz_io import Lenz, LenzAPIError, LenzConnectionError, LenzRequestTimeoutError

pytestmark = pytest.mark.usefixtures("any_client")

BASE = "https://lenz.io/api/v1"
_USAGE = {"plan": "pro"}


@pytest.fixture()
def client() -> Iterator[Any]:
    with make_client(api_key="lenz_test_abc123") as c:
        yield c


@pytest.fixture(autouse=True)
def _no_sleep(any_client: AnyClient) -> None:
    pass


_TRANSIENT = [
    httpx.RemoteProtocolError("Server disconnected without sending a response."),
    httpx.ProxyError("proxy refused"),
    httpx.ReadError("reset"),
]


@pytest.mark.parametrize("failure", _TRANSIENT)
def test_transient_transport_error_retried_and_wrapped(client: Lenz, failure: Exception) -> None:
    with respx.mock(base_url=BASE) as r:
        route = r.get("/me/usage").mock(side_effect=failure)
        with pytest.raises(LenzConnectionError) as ei:
            client.usage()
    assert route.call_count == 4
    assert type(ei.value) is LenzConnectionError
    assert isinstance(ei.value, LenzAPIError) and not isinstance(ei.value, LenzRequestTimeoutError)
    assert ei.value.__cause__ is failure and ei.value.retryable is True

    with respx.mock(base_url=BASE) as r:
        route2 = r.get("/me/usage")
        route2.side_effect = [failure, httpx.Response(200, json=_USAGE)]
        client.usage()
    assert route2.call_count == 2


@pytest.mark.parametrize(
    "failure",
    [
        httpx.UnsupportedProtocol("ftp"),
        httpx.LocalProtocolError("bad header"),
        httpx.InvalidURL("bad url"),
        httpx.DecodingError("bad gzip"),
        httpx.TooManyRedirects("loop"),
        httpx.StreamConsumed(),
    ],
)
def test_unsendable_request_wrapped_and_not_retried(client: Lenz, failure: Exception) -> None:
    with respx.mock(base_url=BASE) as r:
        route = r.get("/me/usage").mock(side_effect=failure)
        with pytest.raises(LenzConnectionError) as ei:
            client.usage()
    assert route.call_count == 1
    assert ei.value.__cause__ is failure and ei.value.retryable is False and ei.value.status_code == 0


def test_unsupported_scheme_and_mid_wait_hangup(client: Lenz) -> None:
    with make_client(api_key="lenz_test", base_url="ftp://lenz.io/api/v1", max_retries=0) as c:
        with pytest.raises(LenzConnectionError) as ei:
            c.usage()
    assert isinstance(ei.value.__cause__, httpx.UnsupportedProtocol)

    done_rev = {"review_id": "r1", "status": "completed", "findings": []}
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(202, json={"review_id": "r1", "status": "queued"})
        poll = r.get("/reviews/r1")
        poll.side_effect = [httpx.RemoteProtocolError("Server disconnected"), httpx.Response(200, json=done_rev)]
        assert client.review_and_wait("Draft.").status == "completed"
    assert poll.call_count == 2

    done_chk = {"check_id": "c1", "verifier": "fact", "status": "completed", "findings": []}
    with respx.mock(base_url=BASE) as r:
        r.post("/check").respond(202, json={"check_id": "c1", "status": "queued"})
        poll2 = r.get("/checks/c1")
        poll2.side_effect = [httpx.RemoteProtocolError("Server disconnected"), httpx.Response(200, json=done_chk)]
        assert client.check_and_wait("A.").status == "completed"
    assert poll2.call_count == 2
