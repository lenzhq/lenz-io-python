"""``iter_reviews()``: every item, page after page. The page size is read from
each response, the start page is honoured, the walk ends on a short or empty
page, and a page is fetched only when the items before it have been consumed.
"""

from __future__ import annotations

from collections.abc import Iterator
from itertools import islice
from typing import Any

import httpx
import pytest
import respx
from conftest import make_client

from lenz_io import Lenz, ReviewListItem

pytestmark = pytest.mark.usefixtures("any_client")


@pytest.fixture()
def client() -> Iterator[Any]:
    with make_client(api_key="lenz_test_abc123") as c:
        yield c


BASE = "https://lenz.io/api/v1"


def _page(start: int, count: int, page: int, page_size: int, total: int = 100) -> dict:
    items = [{"review_id": f"r{start + i}", "status": "completed"} for i in range(count)]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


def _pager(route: respx.Route, pages: dict[int, dict]) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=pages[int(request.url.params["page"])])

    route.side_effect = respond


class TestIterReviews:
    def test_every_page_until_a_short_one(self, client: Lenz) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews")
            _pager(route, {1: _page(0, 2, 1, 2), 2: _page(2, 2, 2, 2), 3: _page(4, 1, 3, 2)})
            items = list(client.iter_reviews())
        assert [i.review_id for i in items] == ["r0", "r1", "r2", "r3", "r4"]
        assert all(isinstance(i, ReviewListItem) for i in items)
        assert [c.request.url.params["page"] for c in route.calls] == ["1", "2", "3"]
        assert all("page_size" not in c.request.url.params for c in route.calls)

    def test_a_full_last_page_ends_on_the_empty_one_after_it(self, client: Lenz) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews")
            _pager(route, {1: _page(0, 2, 1, 2), 2: _page(0, 0, 2, 2)})
            assert len(list(client.iter_reviews())) == 2
        assert route.call_count == 2

    def test_the_page_size_is_read_from_each_response(self, client: Lenz) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews")
            _pager(route, {1: _page(0, 3, 1, 3), 2: _page(3, 3, 2, 5)})
            assert len(list(client.iter_reviews())) == 6
        assert route.call_count == 2

    def test_the_start_page_is_honoured(self, client: Lenz) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews")
            _pager(route, {3: _page(40, 1, 3, 20)})
            items = list(client.iter_reviews(page=3))
        assert [i.review_id for i in items] == ["r40"]
        assert route.calls.last.request.url.params["page"] == "3"

    def test_an_empty_first_page(self, client: Lenz) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews")
            _pager(route, {1: _page(0, 0, 1, 20, total=0)})
            assert list(client.iter_reviews()) == []
        assert route.call_count == 1

    def test_no_prefetch(self, client: Lenz) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews")
            _pager(route, {1: _page(0, 2, 1, 2), 2: _page(2, 2, 2, 2)})
            it = client.iter_reviews()
            assert route.call_count == 0
            assert [i.review_id for i in islice(it, 2)] == ["r0", "r1"]
            assert route.call_count == 1
            next(it)
            assert route.call_count == 2

    def test_it_stops_when_the_pages_read_reach_the_total(self, client: Lenz) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews")
            _pager(route, {1: _page(0, 2, 1, 2, total=4), 2: _page(2, 2, 2, 2, total=4)})
            assert len(list(client.iter_reviews())) == 4
        assert route.call_count == 2

    def test_it_stops_when_the_server_answers_another_page(self, client: Lenz) -> None:
        first, clamped = _page(0, 2, 1, 2), _page(0, 2, 1, 2)
        del first["total"], clamped["total"]
        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews")
            _pager(route, {1: first, 2: clamped})
            items = list(client.iter_reviews())
        assert [i.review_id for i in items] == ["r0", "r1"]
        assert route.call_count == 2

    @pytest.mark.parametrize("page_size", [0, -1, None])
    def test_it_stops_without_a_usable_page_size(self, client: Lenz, page_size: int | None) -> None:
        page = _page(0, 2, 1, 2)
        del page["total"]
        if page_size is None:
            del page["page_size"]
        else:
            page["page_size"] = page_size
        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews")
            _pager(route, {1: page})
            assert len(list(client.iter_reviews())) == 2
        assert route.call_count == 1

    def test_a_missing_total_is_not_read_as_zero(self, client: Lenz) -> None:
        first, second = _page(0, 2, 1, 2), _page(2, 1, 2, 2)
        del first["total"], second["total"]
        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews")
            _pager(route, {1: first, 2: second})
            assert len(list(client.iter_reviews())) == 3
        assert route.call_count == 2

    @pytest.mark.parametrize("page", [0, -3])
    def test_the_start_page_must_be_one_or_more(self, client: Lenz, page: int) -> None:
        with respx.mock(base_url=BASE, assert_all_called=False) as r:
            route = r.get("/reviews")
            with pytest.raises(ValueError, match="page"):
                client.iter_reviews(page=page)
        assert route.call_count == 0
