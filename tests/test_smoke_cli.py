"""Opt-in CLI smoke tests against a real Lenz environment.

The inverse of test_cli.py: instead of mocking the SDK, this drives the real
``lenz`` binary as a subprocess against the live API. It's the only layer that
catches *contract drift* — that the server still produces the shapes our mocked
unit tests assume.

Tagged ``smoke`` (like test_smoke_staging.py) so it's excluded from the normal
suite; run on demand / in the release workflow:

    LENZ_E2E_KEY=lenz_... pytest -m smoke

Skipped if no key is set. Exercises:
  - ``check --depth deep`` on the quickstart statement
  - ``check`` (default ``--verifier fact --depth quick``) on the same statement
  - ``extract`` (free, returns ``statements[]``)
  - ``--version`` (needs no API call)
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.smoke

_LENZ = Path(sys.executable).parent / "lenz"
SMOKE_CLAIM = "Sharks don't get cancer"


def _key() -> str:
    return os.environ.get("LENZ_E2E_KEY") or os.environ.get("LENZ_API_KEY") or ""


@pytest.fixture(autouse=True)
def _require_key_and_binary():
    if not _key():
        pytest.skip("LENZ_E2E_KEY / LENZ_API_KEY not set; CLI smoke is opt-in")
    if not _LENZ.exists():
        pytest.skip(f"lenz console script not found at {_LENZ}; run `pip install -e .[cli]`")


def _run(*args: str, timeout: float = 90.0) -> subprocess.CompletedProcess[str]:
    """Run the real `lenz` binary with the key injected via env."""
    env = {**os.environ, "LENZ_API_KEY": _key()}
    return subprocess.run(
        [str(_LENZ), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )


def test_cli_version_runs_without_api():
    proc = _run("--version", timeout=20)
    assert proc.returncode == 0
    assert "lenz-cli" in proc.stdout


def test_cli_extract_real_contract():
    """`extract` is free; assert the binary returns a parseable statements payload."""
    proc = _run("extract", "Einstein won the 1921 Nobel Prize for his work on relativity", "--json", timeout=60)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data.get("statements"), f"extract returned no statements: {data}"


def test_cli_check_quick_real_contract():
    proc = _run("check", SMOKE_CLAIM, "--json", timeout=60)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data.get("findings"), "check returned zero findings"
    first = data["findings"][0]
    assert first["verdict"]
    assert first["confidence"] in ("high", "medium", "low")


def test_cli_check_deep_real_contract():
    """The quickstart claim at ``--depth deep`` returns a finding with ``fact.verification_id``."""
    proc = _run("check", SMOKE_CLAIM, "--depth", "deep", "--json", "--timeout", "180", timeout=200)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data.get("findings"), "check --depth deep returned no findings"
    first = data["findings"][0]
    assert first["verdict"], "check --depth deep returned no verdict"
    assert first.get("fact", {}).get("verification_id"), "check --depth deep returned no fact.verification_id"
