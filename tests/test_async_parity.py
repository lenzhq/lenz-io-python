"""``AsyncLenz`` user-agent and canonical sync/async method parity."""

from __future__ import annotations

import asyncio
import inspect

import respx

from lenz_io import AsyncLenz, Lenz

API_KEY = "lenz_" + "0" * 32


def test_async_and_sync_public_methods_match() -> None:
    sync_methods = {
        name
        for name, _ in inspect.getmembers(Lenz, predicate=inspect.isfunction)
        if not name.startswith("_") and name != "close"
    }
    async_methods = {
        name
        for name, _ in inspect.getmembers(AsyncLenz, predicate=inspect.isfunction)
        if not name.startswith("_") and name != "aclose"
    }
    assert sync_methods == async_methods


def test_the_user_agent_names_the_async_client() -> None:
    async def run() -> str:
        with respx.mock(assert_all_called=False) as router:
            route = router.get("https://lenz.io/api/v1/me/usage").respond(200, json={})
            async with AsyncLenz(api_key=API_KEY) as client:
                await client.usage()
            return str(route.calls.last.request.headers["User-Agent"])

    agent = asyncio.run(run())
    assert agent.startswith("lenz-io-python/")
    assert agent.endswith("; async)")
    assert agent.split()[0].split("/")[0] == "lenz-io-python"
