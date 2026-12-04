"""Opt-in smoke tests against a real Lenz environment.

Tagged `smoke` so they don't run in the normal unit-test suite. The
release workflow invokes `pytest -m smoke` with `LENZ_E2E_KEY` set; tests
are skipped if the env var is absent.

These exercise the SDK against the live API:
  1. ``extract`` — free, parses ``statements[]``
  2. ``check(verifier="fact", depth="quick")`` — fast 3-model verdict, returns ``findings[]``
  3. ``check_and_wait(verifier="fact", depth="deep")`` — full multi-model verification pipeline
  4. ``cancel_check`` — a ``depth="deep"`` check stopped right after it starts
  5. request options — ``with_options`` and a per-call ``timeout`` on ``check``

Plus webhook signature roundtrip + ``/me/usage`` shape.

Tests are intentionally minimal to keep release smoke short (~1 min, 3 at
worst) and deterministic. The full SDK behavior matrix lives in
test_client.py and test_findings_and_check.py.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os

import pytest

from lenz_io import Lenz, LenzWebhooks, verify_signature

pytestmark = pytest.mark.smoke

LENZ_E2E_KEY = os.environ.get("LENZ_E2E_KEY", "")
LENZ_BASE_URL = os.environ.get("LENZ_BASE_URL", "")  # empty -> production


@pytest.fixture()
def smoke_client():
    if not LENZ_E2E_KEY:
        pytest.skip("LENZ_E2E_KEY not set; smoke tests opt-in")
    kwargs = {"api_key": LENZ_E2E_KEY}
    if LENZ_BASE_URL:
        kwargs["base_url"] = LENZ_BASE_URL
    with Lenz(**kwargs) as c:
        yield c


def test_quickstart_claim_checks_at_deep_depth(smoke_client):
    """The quickstart statement through a real ``/check`` deep run."""
    res = smoke_client.check_and_wait(
        verifier="fact",
        depth="deep",
        items=[{"statement": "Sharks don't get cancer"}],
        timeout=180,
    )
    assert res.findings, "check_and_wait returned zero findings"
    assert res.findings[0].verdict


def test_a_check_can_be_cancelled(smoke_client):
    """``cancel_check`` answers 200 whatever the state of the run: stopped by
    this call, or already ended. Neither is an error, so the test cannot be flaky.
    """
    started = smoke_client.check(
        verifier="fact",
        depth="deep",
        items=[{"statement": "The Eiffel Tower is in Paris"}],
    )
    assert started.check_id
    if started.status == "completed":
        assert started.findings and started.findings[0].verdict
        return
    result = smoke_client.cancel_check(started.check_id)
    assert result.check_id == started.check_id
    if result.status == "cancelled":
        again = smoke_client.cancel_check(started.check_id)
        assert (again.check_id, again.status) == (started.check_id, "cancelled")
    else:
        assert result.status in ("completed", "failed")


def test_quick_check_returns_typed_findings(smoke_client):
    """``/check`` with ``verifier="fact", depth="quick"`` is sync (~15s) and returns ``findings[]``."""
    out = smoke_client.check(
        verifier="fact",
        depth="quick",
        items=[{"statement": "Sharks don't get cancer"}],
    )
    assert out.findings, "check returned zero findings"
    first = out.findings[0]
    assert first.statement
    assert first.verdict
    assert first.confidence in ("high", "medium", "low")


def test_request_options_reach_the_live_api(smoke_client):
    """The request options on a real call: a copy with its own retries and an
    extra header, and a per-call timeout."""
    copy = smoke_client.with_options(max_retries=1, extra_headers={"X-Smoke-Check": "request-options"})
    out = copy.check(
        verifier="fact",
        depth="quick",
        items=[{"statement": "Sharks don't get cancer"}],
        timeout=120,
    )
    assert out.findings and out.findings[0].verdict


def test_webhook_signature_roundtrip():
    """The signing path matches the server. Cross-check against a known payload."""
    secret = "whsec_smoke_fixed"
    body = json.dumps({"event": "verification.completed", "task_id": "tsk_smoke"}).encode()
    sig = f"sha256={hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()}"
    assert verify_signature(body, sig, secret) is True

    wh = LenzWebhooks(secret=secret)
    event = wh.parse(body, {"X-Lenz-Signature": sig})
    assert event.event == "verification.completed"


def test_me_usage_returns_populated_structure(smoke_client):
    u = smoke_client.usage()
    assert isinstance(u.plan, str)
    assert isinstance(u.credits.remaining, int)
    assert u.costs["verify"] > 0
    for cap in (u.verify, u.ask, u.assess):
        assert isinstance(cap.quota_remaining, int)
        assert isinstance(cap.remaining, int)
        assert isinstance(cap.bonus, int)
    assert u.assess.remaining == u.credits.remaining // u.costs["assess"]
    assert isinstance(u.extract.daily_limit, int)


def test_extract_returns_parseable_statements(smoke_client):
    """``/extract`` is free; verify the SDK parses ``statements[]`` cleanly."""
    brief = (
        "Albert Einstein won the 1921 Nobel Prize in Physics for his theory "
        "of general relativity. He developed the special theory of relativity "
        "in 1905 while working as a patent clerk in Bern. Born in Ulm in "
        "1879, he emigrated to the US in 1933 and joined the Institute for "
        "Advanced Study."
    )
    out = smoke_client.extract(text=brief)
    assert out.statements and all(s.statement.strip() for s in out.statements), "extract returned no statements"
