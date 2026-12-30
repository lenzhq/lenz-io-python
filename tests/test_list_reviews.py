"""Tests for ``list_reviews``, ``iter_reviews``, ``delete_review``, and keyless ``get_review``."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx

from lenz_io import (
    AsyncLenz,
    Lenz,
    LenzAuthError,
    LenzMissingKeyError,
    LenzUsageError,
    ReviewList,
    ReviewListItem,
)
from lenz_io.errors import ResponseHeaders

BASE = "https://lenz.io/api/v1"
KEY = "lenz_test_abc123"


def _sample_item(idx: int, **overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "review_id": f"rev_{idx}",
        "status": "completed",
        "result": "clean",
        "created_at": "2027-02-01T12:00:00Z",
        "completed_at": "2027-02-01T12:05:00Z",
        "language": "en",
        "policy": {"max_checks": 50, "verifiers": ["fact", "citation"], "suggest_edits": False},
        "stats": {
            "triage": {"fix": 0, "review": 0, "ok": 2, "not_checked": 0},
            "completed": 2,
            "failed": 0,
            "unchecked": 0,
            "sources": 6,
            "domains": 3,
        },
        "credits": {"charged": 2},
        "failure": None,
    }
    item.update(overrides)
    return item


def _reviews_page(start: int, count: int, page: int, page_size: int, total: int = 100) -> dict[str, Any]:
    return {
        "items": [_sample_item(start + i) for i in range(count)],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@pytest.fixture()
def client() -> Iterator[Lenz]:
    with Lenz(api_key=KEY) as c:
        yield c


@pytest.fixture()
def async_client() -> Iterator[AsyncLenz]:
    yield AsyncLenz(api_key=KEY)


def test_list_reviews_default_and_explicit_query(client: Lenz) -> None:
    with respx.mock(base_url=BASE) as r:
        route = r.get("/reviews").mock(
            side_effect=[
                httpx.Response(200, json=_reviews_page(0, 2, 1, 20, total=2), headers={"X-Request-ID": "req_1"}),
                httpx.Response(200, json=_reviews_page(50, 10, 2, 50, total=60)),
            ]
        )
        res1 = client.list_reviews()
        res2 = client.list_reviews(page=2, page_size=50)
    assert isinstance(res1, ReviewList) and len(res1.items) == 2
    assert isinstance(res1.items[0], ReviewListItem) and res1.items[0].result == "clean"
    assert res1.http_status == 200 and isinstance(res1.headers, ResponseHeaders)
    assert res1.headers["x-request-id"] == "req_1"
    assert res1.items[0].http_status is None and res1.items[0].headers is None
    assert "page_size" not in route.calls[0].request.url.params
    assert route.calls[1].request.url.params["page"] == "2"
    assert route.calls[1].request.url.params["page_size"] == "50"
    assert len(res2.items) == 10


@pytest.mark.asyncio
async def test_async_list_and_iter_reviews(async_client: AsyncLenz) -> None:
    pages = {1: _reviews_page(0, 3, 1, 3, total=5), 2: _reviews_page(3, 2, 2, 3, total=5)}
    with respx.mock(base_url=BASE) as r:
        route = r.get("/reviews")
        route.side_effect = lambda req: httpx.Response(200, json=pages[int(req.url.params["page"])])
        async with async_client as c:
            res = await c.list_reviews(page=1, page_size=3)
            assert len(res.items) == 3
            items = [item async for item in c.iter_reviews(page_size=3)]
    assert [i.review_id for i in items] == [f"rev_{n}" for n in range(5)]


@pytest.mark.parametrize("size", [0, -1, 101, True, False, 2.5, "20"])
def test_list_and_iter_page_size_validation(client: Lenz, size: Any) -> None:
    with pytest.raises(LenzUsageError) as e1:
        client.list_reviews(page_size=size)
    assert (e1.value.code, e1.value.param) == ("invalid_page_size", "page_size")
    with pytest.raises(LenzUsageError) as e2:
        client.iter_reviews(page_size=size)
    assert (e2.value.code, e2.value.param) == ("invalid_page_size", "page_size")


@pytest.mark.parametrize("bad_page", [0, -1, False, True, "1"])
def test_iter_page_validation(client: Lenz, bad_page: Any) -> None:
    with pytest.raises(LenzUsageError) as e:
        client.iter_reviews(page=bad_page)
    assert (e.value.code, e.value.param) == ("invalid_page", "page")


def test_delete_review_200_404_and_403(client: Lenz) -> None:
    with respx.mock(base_url=BASE) as r:
        r.delete("/reviews/rev_123").mock(
            side_effect=[
                httpx.Response(200, json={"ok": True}),
                httpx.Response(404, json={"detail": "Not found."}),
                httpx.Response(403, json={"detail": "Forbidden."}),
            ]
        )
        assert client.delete_review("rev_123") is True
        assert client.delete_review("rev_123") is True
        with pytest.raises(LenzAuthError):
            client.delete_review("rev_123")


@pytest.mark.asyncio
async def test_async_delete_review_200_and_404(async_client: AsyncLenz) -> None:
    with respx.mock(base_url=BASE) as r:
        r.delete("/reviews/rev_123").mock(
            side_effect=[httpx.Response(200, json={"ok": True}), httpx.Response(404, json={"detail": "Not found."})]
        )
        async with async_client as c:
            assert await c.delete_review("rev_123") is True
            assert await c.delete_review("rev_123") is True


def test_get_review_keyless_and_with_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LENZ_API_KEY", raising=False)
    review_body = {**_sample_item(1, review_id="rev_unlisted"), "findings": []}
    with Lenz() as unauth, respx.mock(base_url=BASE) as r:
        route = r.get("/reviews/rev_unlisted").respond(200, json=review_body)
        res = unauth.get_review("rev_unlisted")
        assert res.review_id == "rev_unlisted"
        assert "authorization" not in route.calls.last.request.headers
        with pytest.raises(LenzMissingKeyError):
            unauth.wait_for_review("rev_unlisted")

    with Lenz(api_key=KEY) as authed, respx.mock(base_url=BASE) as r:
        route = r.get("/reviews/rev_unlisted").respond(200, json=review_body)
        authed.get_review("rev_unlisted")
        assert route.calls.last.request.headers["authorization"] == f"Bearer {KEY}"
