"""``lenz check``: the request body each flag produces, and the flag
combinations refused before anything is sent.

The client is the real SDK client with only the network stubbed (respx), so
the assertions read the body that would reach the server.
"""

from __future__ import annotations

import json

import pytest
import respx
from typer.testing import CliRunner

from lenz_io import Lenz
from lenz_io.cli import _run, config as cfg, normalize_argv
from lenz_io.cli.app import app

BASE = "https://lenz.io/api/v1"
runner = CliRunner()

_COMPLETED = {
    "check_id": "chk_cli",
    "verifier": "fact",
    "status": "completed",
    "outcome": "clean",
    "created_at": "2026-10-12T10:00:00Z",
    "completed_at": "2026-10-12T10:00:12Z",
    "language": "en",
    "poll_after_seconds": None,
    "credits": {"charged": 1},
    "findings": [],
    "failure": None,
}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.delenv("LENZ_BASE_URL", raising=False)
    monkeypatch.setenv("LENZ_API_KEY", "lenz_test_key")
    monkeypatch.setattr(cfg, "config_path", lambda: tmp_path / "config.json")
    monkeypatch.setattr("lenz_io.client.time.sleep", lambda s: None)
    monkeypatch.setattr(_run, "build_client", lambda **kw: Lenz(api_key="lenz_test_key"))


def _invoke(*args: str):
    return runner.invoke(app, normalize_argv(list(args)))


def _sent(*args: str, verifier: str = "fact") -> dict:
    with respx.mock(base_url=BASE) as r:
        post = r.post("/check").respond(200, json=dict(_COMPLETED, verifier=verifier))
        result = _invoke("--json", "check", *args)
    assert result.exit_code == 0, result.output
    return json.loads(post.calls.last.request.content)


def test_plain_check_sends_statement_only():
    body = _sent("The EU AI Act entered into force on 1 August 2024.")
    assert body["verifier"] == "fact"
    assert body["items"] == [{"statement": "The EU AI Act entered into force on 1 August 2024."}]
    for key in ("context", "exclude_sources", "supplied_sources", "review_id"):
        assert key not in body


def test_context_is_sent():
    body = _sent("It entered into force in 2024.", "--context", "EU Regulation 2024/1689 (the AI Act)")
    assert body["context"] == "EU Regulation 2024/1689 (the AI Act)"


def test_exclude_sources_is_repeatable():
    body = _sent("A claim.", "--exclude-sources", "example.com", "--exclude-sources", "10.1000/xyz")
    assert body["exclude_sources"] == ["example.com", "10.1000/xyz"]


def test_exclude_sources_is_refused_for_a_non_fact_verifier():
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        post = r.post("/check").respond(200, json=_COMPLETED)
        result = _invoke("--json", "check", "2 + 2 = 5", "--verifier", "math", "--exclude-sources", "example.com")
    assert result.exit_code == 2
    assert not post.called


@pytest.mark.parametrize("flag", ["--source-file", "--supplied-source"])
def test_supplied_source_files_are_sent(tmp_path, flag):
    a = tmp_path / "report.txt"
    a.write_text("Revenue was 10M in 2025.", encoding="utf-8")
    b = tmp_path / "memo.txt"
    b.write_text("Headcount was 40.", encoding="utf-8")
    body = _sent("Revenue was 10M.", flag, f"title=Annual report:{a}", flag, str(b))
    assert body["supplied_sources"] == [
        {"text": "Revenue was 10M in 2025.", "title": "Annual report"},
        {"text": "Headcount was 40.", "title": "memo.txt"},
    ]


def test_review_id_is_sent_with_the_statement():
    body = _sent("A claim.", "--review-id", "rev_abc")
    assert body["review_id"] == "rev_abc"
    assert body["items"] == [{"statement": "A claim."}]


def test_review_index_alone_checks_the_review_statement():
    body = _sent("--review-id", "rev_abc", "--review-index", "3", "--review-index", "5")
    assert body["review_id"] == "rev_abc"
    assert body["items"] == [{"review_index": 3}, {"review_index": 5}]


def test_review_index_pairs_with_statements_in_order():
    body = _sent("First.", "Second.", "--review-id", "rev_abc", "--review-index", "0", "--review-index", "2")
    assert body["items"] == [{"statement": "First.", "review_index": 0}, {"statement": "Second.", "review_index": 2}]


@pytest.mark.parametrize(
    "args",
    [
        ["A claim.", "--review-index", "1"],
        ["A claim.", "--review-id", ""],
        ["--review-id", "   ", "--review-index", "0"],
        ["One.", "Two.", "--review-id", "rev_abc", "--review-index", "1"],
        ["A claim.", "--review-id", "rev_abc", "--context", "x"],
        ["A claim.", "--review-id", "rev_abc", "--exclude-sources", "example.com"],
    ],
)
def test_conflicting_review_flags_are_refused_before_sending(args):
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        post = r.post("/check").respond(200, json=_COMPLETED)
        result = _invoke("--json", "check", *args)
    assert result.exit_code == 2, result.output
    assert not post.called


def test_review_id_conflicts_with_source_file(tmp_path):
    doc = tmp_path / "source.txt"
    doc.write_text("Some text.", encoding="utf-8")
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        post = r.post("/check").respond(200, json=_COMPLETED)
        result = _invoke("--json", "check", "A claim.", "--review-id", "rev_abc", "--source-file", str(doc))
    assert result.exit_code == 2, result.output
    assert not post.called


def test_math_verifier_passes_context():
    body = _sent("2 + 2 = 5", "--verifier", "math", "--context", "Arithmetic", verifier="math")
    assert body["verifier"] == "math"
    assert body["context"] == "Arithmetic"


def test_help_banner_leads_with_review_extract_check():
    result = _invoke("--help")
    assert result.exit_code == 0
    out = result.output
    assert out.index("lenz review") < out.index("lenz extract") < out.index("lenz check") < out.index("assess")


def test_verify_step_labels_cover_four_stages_and_tolerate_legacy_debate():
    from lenz_io.cli.verify import _step_label

    assert _step_label("framing", 1, 4) == "Verifying… Framing the claim (1/4)"
    assert _step_label("research", 2, 4) == "Verifying… Gathering evidence (2/4)"
    assert _step_label("adjudication", 3, 4) == "Verifying… Panel review (3/4)"
    assert _step_label("panel_review", 3, 4) == "Verifying… Panel review (3/4)"
    assert _step_label("conclusion", 4, 4) == "Verifying… Writing the verdict (4/4)"
    # An older server reporting `debate` renders neutrally without crashing or naming a retired stage.
    label = _step_label("debate", 3, 5)
    assert "debate" not in label.lower() and "weighing" not in label.lower()
