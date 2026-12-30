"""Multi-user connector options: ``with_options(api_key=...)``, lone UTF-16
surrogates, non-JSON/empty/redirect 2xx handling, and ``LenzApiVersionError``.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from typing import Any, NamedTuple

import httpx
import pytest
import respx
from conftest import AnyClient, make_client

from lenz_io import (
    AsyncLenz,
    Lenz,
    LenzAPIError,
    LenzApiVersionError,
    LenzAuthError,
    LenzError,
    LenzInvalidResponseError,
)

pytestmark = pytest.mark.usefixtures("any_client")

BASE = "https://lenz.io/api/v1"
KEY = "lenz_test_abc123"
_USAGE = {"plan": "free", "credits": {"total": 100, "used": 40, "remaining": 60, "extra": 5}, "costs": {"check": 1}}


@pytest.fixture()
def client() -> Iterator[Any]:
    with make_client(api_key=KEY) as c:
        yield c


def _auth(route: respx.Route) -> list[str | None]:
    return [c.request.headers.get("Authorization") for c in route.calls]


class TestWithOptionsApiKey:
    def test_copy_sends_its_own_key_and_omitted_keeps_parents(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.get("/me/usage").respond(200, json=_USAGE)
            client.with_options(api_key="lat_user_token").usage()
            client.usage()
            client.with_options(max_retries=0).usage()
            client.with_options(api_key="lat_a").with_options(timeout=5).usage()
        assert _auth(route) == ["Bearer lat_user_token", f"Bearer {KEY}", f"Bearer {KEY}", "Bearer lat_a"]

    @pytest.mark.parametrize("key", ["", "  ", None])
    def test_empty_key_is_no_key_and_never_reads_env(
        self, client: Any, monkeypatch: pytest.MonkeyPatch, key: Any
    ) -> None:
        monkeypatch.setenv("LENZ_API_KEY", "lenz_env_key")
        copy = client.with_options(api_key=key)
        with respx.mock(base_url=BASE, assert_all_called=False) as r:
            usage = r.get("/me/usage").respond(200, json=_USAGE)
            with pytest.raises(LenzAuthError):
                copy.usage()
        assert usage.call_count == 0

    @pytest.mark.parametrize("key", [123, b"lenz_x", ["k"]])
    def test_non_string_key_raises(self, client: Any, key: Any) -> None:
        with pytest.raises(ValueError, match="api_key"):
            client.with_options(api_key=key)

    def test_copy_never_closes_pool(self) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.get("/me/usage").respond(200, json=_USAGE)
            with make_client(api_key=KEY) as parent:
                with parent.with_options(api_key="lat_a"):
                    pass
                parent.usage()
        assert route.call_count == 1


@pytest.mark.sync_only
def test_two_copies_on_one_pool_concurrently_sync_and_async() -> None:
    barrier = threading.Barrier(2, timeout=5)
    seen_sync: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_sync.append((request.url.params["who"], request.headers["Authorization"]))
        barrier.wait()
        return httpx.Response(200, json={"items": [], "total": 0, "page": 1, "page_size": 20})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http, Lenz(api_key=KEY, http_client=http) as parent:
        a, b = parent.with_options(api_key="lat_alice"), parent.with_options(api_key="lat_bob")
        threads = [
            threading.Thread(target=lambda: a._request("GET", "/reviews", params={"who": "alice"})),
            threading.Thread(target=lambda: b._request("GET", "/reviews", params={"who": "bob"})),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert sorted(seen_sync) == [("alice", "Bearer lat_alice"), ("bob", "Bearer lat_bob")]

    seen_async: list[tuple[str, str]] = []

    async def run() -> None:
        both = asyncio.Event()

        async def ahandler(request: httpx.Request) -> httpx.Response:
            seen_async.append((request.url.params["who"], request.headers["Authorization"]))
            if len(seen_async) == 2:
                both.set()
            await asyncio.wait_for(both.wait(), 5)
            return httpx.Response(200, json={"items": [], "total": 0, "page": 1, "page_size": 20})

        async with httpx.AsyncClient(transport=httpx.MockTransport(ahandler)) as http:
            async with AsyncLenz(api_key=KEY, http_client=http) as parent:
                a, b = parent.with_options(api_key="lat_alice"), parent.with_options(api_key="lat_bob")
                await asyncio.gather(
                    a._request("GET", "/reviews", params={"who": "alice"}),
                    b._request("GET", "/reviews", params={"who": "bob"}),
                )

    asyncio.run(run())
    assert sorted(seen_async) == [("alice", "Bearer lat_alice"), ("bob", "Bearer lat_bob")]


class TestLoneSurrogates:
    def test_lone_surrogates_go_out_as_replacement_char(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/check").respond(200, json={"check_id": "chk_1", "status": "completed", "findings": []})
            q = r.get("/test").respond(200, json={})
            client.check("A\ud800B \udfff.", idempotency_key="k")
            client._request("GET", "/test", params={"search": "q\ud800"})
        assert b"\xef\xbf\xbd" in route.calls.last.request.content
        assert json.loads(route.calls.last.request.content)["items"] == [{"statement": "A\ufffdB \ufffd."}]
        assert q.calls.last.request.url.params["search"] == "q\ufffd"

    def test_namedtuple_in_body_and_surrogate_in_path_id(self, client: Any) -> None:
        class Two(NamedTuple):
            a: str
            b: str

        with respx.mock(base_url=BASE) as r:
            route = r.post("/check").respond(200, json={"check_id": "chk_1", "status": "completed", "findings": []})
            client.check(items=Two("One.", "Two\ud800."))
        assert json.loads(route.calls.last.request.content)["items"] == [
            {"statement": "One."},
            {"statement": "Two\ufffd."},
        ]
        with pytest.raises(ValueError):
            client.get_review("a\ud800")


class TestUnreadableSuccess:
    def test_non_json_2xx_raises_invalid_response(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            r.get("/me/usage").respond(200, content=b"<html>proxy</html>", headers={"X-Request-ID": "req-9"})
            with pytest.raises(LenzInvalidResponseError) as ei:
                client.usage()
        assert isinstance(ei.value, (LenzAPIError, LenzError, json.JSONDecodeError))
        assert (ei.value.status_code, ei.value.request_id, ei.value.body_text) == (200, "req-9", "<html>proxy</html>")

    def test_body_text_truncated_without_splitting_chars(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            r.get("/me/usage").respond(200, content=("x" * 999 + "\U0001f600" * 5).encode())
            with pytest.raises(LenzInvalidResponseError) as ei:
                client.usage()
        assert ei.value.body_text == "x" * 999 + "\U0001f600\u2026"

    @pytest.mark.parametrize("status", [200, 204, 301, 302, 307])
    def test_empty_2xx_and_redirects_raise(self, client: Any, status: int) -> None:
        with respx.mock(base_url=BASE) as r:
            r.get("/me/usage").respond(status, content=b"", headers={"Location": "https://e.x/"})
            with pytest.raises(LenzInvalidResponseError) as ei:
                client.usage()
        assert ei.value.status_code == status


def test_version_error_names_expected_2027_02_01(client: Any) -> None:
    with respx.mock(base_url=BASE) as r:
        r.get("/me/usage").respond(200, json=_USAGE, headers={"X-Lenz-API-Version": "2026-10-11"})
        with pytest.raises(LenzApiVersionError) as ei:
            client.usage()
    assert ei.value.message == "The API answered 2026-10-11; this SDK reads 2027-02-01 only."
    assert ei.value.served_version == "2026-10-11"
    assert ei.value.expected_version == "2027-02-01"
    assert AnyClient.current is not None
