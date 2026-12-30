"""Small gaps on both clients: ``page_size`` on ``list_reviews``/``iter_reviews``,
``api_key=""`` never reading ``LENZ_API_KEY``, and ``user_agent`` through borrowed ``http_client``.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx
from conftest import make_client, make_http

from lenz_io import LenzAuthError

pytestmark = pytest.mark.usefixtures("any_client")

BASE = "https://lenz.io/api/v1"
KEY = "lenz_test_abc123"
_USAGE = {"plan": "free"}


def _page(start: int, count: int, page: int, page_size: int, total: int = 100) -> dict[str, Any]:
    items = [{"review_id": f"r{start + i}", "status": "completed"} for i in range(count)]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@pytest.fixture()
def client() -> Iterator[Any]:
    with make_client(api_key=KEY) as c:
        yield c


class TestPageSize:
    def test_list_sends_page_size_when_given_and_omits_by_default(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews").respond(200, json=_page(0, 2, 1, 50))
            res = client.list_reviews(page_size=50)
            client.list_reviews()
            client.list_reviews(page_size=None)
        assert route.calls[0].request.url.params["page_size"] == "50"
        assert res.page_size == 50
        assert "page_size" not in route.calls[1].request.url.params
        assert "page_size" not in route.calls[2].request.url.params

    @pytest.mark.parametrize("size", [1, 100])
    def test_bounds_accepted(self, client: Any, size: int) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews").respond(200, json=_page(0, 0, 1, size, total=0))
            client.list_reviews(page_size=size)
        assert route.calls.last.request.url.params["page_size"] == str(size)

    @pytest.mark.parametrize("size", [0, -1, 101, True, False, 2.0, "20"])
    def test_bad_page_size_refused_before_request(self, client: Any, size: Any) -> None:
        with respx.mock(base_url=BASE, assert_all_called=False) as r:
            route = r.get("/reviews").respond(200, json=_page(0, 0, 1, 20, total=0))
            with pytest.raises(ValueError, match="page_size"):
                client.list_reviews(page_size=size)
            with pytest.raises(ValueError, match="page_size"):
                client.iter_reviews(page_size=size)
        assert route.call_count == 0

    def test_iter_sends_page_size_on_every_page(self, client: Any) -> None:
        pages = {1: _page(0, 3, 1, 3, total=7), 2: _page(3, 3, 2, 3, total=7), 3: _page(6, 1, 3, 3, total=7)}
        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews")
            route.side_effect = lambda request: httpx.Response(200, json=pages[int(request.url.params["page"])])
            items = list(client.iter_reviews(page_size=3))
        assert [i.review_id for i in items] == [f"r{n}" for n in range(7)]
        assert [c.request.url.params["page_size"] for c in route.calls] == ["3", "3", "3"]


class TestEmptyApiKey:
    @pytest.mark.parametrize("key", ["", "   ", "\t\n"])
    def test_empty_key_never_reads_env(self, monkeypatch: pytest.MonkeyPatch, key: str) -> None:
        monkeypatch.setenv("LENZ_API_KEY", "lenz_env_key")
        with respx.mock(base_url=BASE, assert_all_called=False) as r:
            route = r.get("/me/usage").respond(200, json=_USAGE)
            with make_client(api_key=key) as c, pytest.raises(LenzAuthError):
                c.usage()
        assert route.call_count == 0

    def test_omitted_key_reads_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("LENZ_API_KEY", "lenz_env_key")
        with respx.mock(base_url=BASE) as r:
            route = r.get("/me/usage").respond(200, json=_USAGE)
            with make_client() as c:
                c.usage()
        assert route.calls.last.request.headers["Authorization"] == "Bearer lenz_env_key"


class TestBorrowedClientUserAgent:
    def _sent_agent(self, **kwargs: Any) -> tuple[str, Any]:
        with respx.mock(base_url=BASE) as r:
            route = r.get("/me/usage").respond(200, json=_USAGE)
            with make_client(api_key=KEY, **kwargs) as c:
                c.usage()
        return str(route.calls.last.request.headers["User-Agent"]), route

    def test_user_agent_precedence_through_borrowed_client(self) -> None:
        with make_http() as http:
            agent, route = self._sent_agent(http_client=http, user_agent="my-app/1.0")
            assert agent == "my-app/1.0"
            assert http.headers["User-Agent"].startswith("python-httpx/")
            assert route.calls.last.request.headers["X-Lenz-API-Version"] == "2027-02-01"
            sdk_agent, _ = self._sent_agent(http_client=http)
            assert sdk_agent.startswith("lenz-io-python/")

        with make_http(headers={"User-Agent": "corp-proxy/2"}) as http2:
            assert self._sent_agent(http_client=http2)[0] == "corp-proxy/2"
            assert self._sent_agent(http_client=http2, user_agent="my-app/1.0")[0] == "my-app/1.0"

        with respx.mock(base_url=BASE) as r:
            route2 = r.get("/me/usage").respond(200, json=_USAGE)
            with make_http() as http3, make_client(api_key=KEY, http_client=http3, user_agent="my-app/1.0") as c:
                c.usage(extra_headers={"User-Agent": "per-call/3"})
                c.with_options(max_retries=0).usage()
        assert route2.calls[0].request.headers["User-Agent"] == "per-call/3"
        assert route2.calls[1].request.headers["User-Agent"] == "my-app/1.0"
