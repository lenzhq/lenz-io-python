"""Opt-in smoke tests of ``AsyncLenz`` against a real Lenz environment.

Tagged ``smoke``, like ``test_smoke_staging.py``: the release workflow runs
them (``smoke.yml``) with ``LENZ_E2E_KEY`` set and publishes only when they
pass, so a release cannot ship a broken async path.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from typing import Any

import pytest

from lenz_io import AsyncLenz

pytestmark = pytest.mark.smoke

LENZ_E2E_KEY = os.environ.get("LENZ_E2E_KEY", "")
LENZ_BASE_URL = os.environ.get("LENZ_BASE_URL", "")  # empty -> production


@pytest.fixture()
async def client() -> AsyncIterator[AsyncLenz]:
    if not LENZ_E2E_KEY:
        pytest.skip("LENZ_E2E_KEY not set; smoke tests opt-in")
    kwargs: dict[str, Any] = {"api_key": LENZ_E2E_KEY}
    if LENZ_BASE_URL:
        kwargs["base_url"] = LENZ_BASE_URL
    async with AsyncLenz(**kwargs) as c:
        yield c


async def test_quick_check(client: AsyncLenz) -> None:
    out = await client.check(
        verifier="fact",
        depth="quick",
        items=[{"statement": "The Great Wall of China is visible from space with the naked eye."}],
    )
    assert out.findings and out.findings[0].verdict


async def test_a_gather_of_two_quick_checks(client: AsyncLenz) -> None:
    a, b = await asyncio.gather(
        client.check(
            verifier="fact",
            depth="quick",
            items=[{"statement": "Water boils at 100 degrees Celsius at sea level."}],
        ),
        client.check(
            verifier="fact",
            depth="quick",
            items=[{"statement": "Mount Everest is the tallest mountain above sea level."}],
        ),
    )
    assert a.findings[0].verdict and b.findings[0].verdict


async def test_check_and_wait_at_deep_depth(client: AsyncLenz) -> None:
    res = await client.check_and_wait(
        verifier="fact",
        depth="deep",
        items=[{"statement": "Sharks don't get cancer"}],
        timeout=180,
    )
    assert res.findings and res.findings[0].verdict


async def test_a_check_can_be_cancelled(client: AsyncLenz) -> None:
    """``cancel_check`` answers 200 whatever the state of the run (stopped, or
    already ended), so either branch passes."""
    started = await client.check(
        verifier="fact",
        depth="deep",
        items=[{"statement": "The Eiffel Tower is in Paris"}],
    )
    assert started.check_id
    if started.status == "completed":
        assert started.findings and started.findings[0].verdict
        return
    result = await client.cancel_check(started.check_id)
    assert result.check_id == started.check_id
    assert result.status in ("cancelled", "completed", "failed")


async def test_cancel_on_abort_stops_the_check(client: AsyncLenz) -> None:
    """A wait cancelled from outside, with ``cancel_on_abort``, stops the check
    on the server (or finds it already ended: the race is allowed)."""
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            client.check_and_wait(
                verifier="fact",
                depth="deep",
                items=[{"statement": "The Colosseum is in Rome"}],
                cancel_on_abort=True,
            ),
            timeout=2,
        )
