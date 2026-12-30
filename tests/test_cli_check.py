"""``lenz check``: canonical 2027-02-01 flags, validation, and rendering."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest
import respx
from rich.console import Console
from typer.testing import CliRunner

from lenz_io import Check, Lenz
from lenz_io.cli import _run, config as cfg, normalize_argv
from lenz_io.cli.app import app
from lenz_io.cli.render import Output, render_check

BASE = "https://lenz.io/api/v1"
runner = CliRunner()

_COMPLETED = {
    "check_id": "chk_cli",
    "verifier": "fact",
    "status": "completed",
    "result": "clean",
    "created_at": "2027-02-01T10:00:00Z",
    "completed_at": "2027-02-01T10:00:12Z",
    "language": "en",
    "poll_after_seconds": None,
    "credits": {"charged": 1},
    "findings": [],
    "failure": None,
}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("LENZ_BASE_URL", raising=False)
    monkeypatch.setenv("LENZ_API_KEY", "lenz_test_key")
    monkeypatch.setattr(cfg, "config_path", lambda: tmp_path / "config.json")
    monkeypatch.setattr("lenz_io.client.time.sleep", lambda s: None)
    monkeypatch.setattr(_run, "build_client", lambda **kw: Lenz(api_key="lenz_test_key"))


def _invoke(*args: str) -> Any:
    return runner.invoke(app, normalize_argv(list(args)))


def _sent(*args: str, verifier: str = "fact") -> dict[str, Any]:
    with respx.mock(base_url=BASE) as r:
        post = r.post("/check").respond(200, json=dict(_COMPLETED, verifier=verifier))
        result = _invoke("--json", "check", *args)
    assert result.exit_code == 0, result.output
    return json.loads(post.calls.last.request.content)


def test_plain_check_sends_statement_only() -> None:
    body = _sent("The EU AI Act entered into force on 1 August 2024.")
    assert body["verifier"] == "fact"
    assert body["items"] == [{"statement": "The EU AI Act entered into force on 1 August 2024."}]
    for key in ("context", "exclude_sources", "supplied_sources"):
        assert key not in body


def test_context_and_exclude_sources() -> None:
    body = _sent(
        "It entered into force in 2024.",
        "--context",
        "EU Regulation 2024/1689 (the AI Act)",
        "--exclude-sources",
        "example.com",
        "--exclude-sources",
        "10.1000/xyz",
    )
    assert body["context"] == "EU Regulation 2024/1689 (the AI Act)"
    assert body["exclude_sources"] == ["example.com", "10.1000/xyz"]


def test_non_fact_check_verifier_and_removed_verifiers_rejected() -> None:
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        post = r.post("/check").respond(200, json=_COMPLETED)
        for bad_v in ("math", "logic", "visual", "reference"):
            result = _invoke("--json", "check", "2 + 2 = 5", "--verifier", bad_v)
            assert result.exit_code == 2, bad_v
        res_ex = _invoke(
            "--json", "check", "A cited statement.", "--verifier", "citation", "--exclude-sources", "a.com"
        )
        assert res_ex.exit_code == 2
        assert not post.called


@pytest.mark.parametrize("flag", ["--source-file", "--supplied-source"])
def test_supplied_source_files_are_sent(tmp_path: Path, flag: str) -> None:
    a = tmp_path / "report.txt"
    a.write_text("Revenue was 10M in 2025.", encoding="utf-8")
    b = tmp_path / "memo.txt"
    b.write_text("Headcount was 40.", encoding="utf-8")
    body = _sent("Revenue was 10M.", flag, f"title=Annual report:{a}", flag, str(b))
    assert body["supplied_sources"] == [
        {"text": "Revenue was 10M in 2025.", "title": "Annual report"},
        {"text": "Headcount was 40.", "title": "memo.txt"},
    ]


def test_help_banner_lists_canonical_commands_without_legacy() -> None:
    result = _invoke("--help")
    assert result.exit_code == 0
    out = result.output
    assert out.index("lenz review") < out.index("lenz extract") < out.index("lenz check")
    for removed in ("lenz assess", "lenz verify", "lenz citecheck"):
        assert removed not in out


def test_render_check_displays_warnings_verdicts_and_stats_footer() -> None:
    def _render(payload: dict[str, Any]) -> str:
        buf = io.StringIO()
        out = Output(json_mode=False, no_color=True)
        out.json_mode = False
        out.console = Console(file=buf, no_color=True, width=200, highlight=False)
        render_check(out, Check.model_validate(payload))
        return buf.getvalue()

    body = dict(
        _COMPLETED,
        findings=[
            {
                "index": 0,
                "verifier": "fact",
                "status": "completed",
                "triage": "ok",
                "statement": "Water boils at 100°C at sea level.",
                "verdict": "Supported",
                "confidence": "high",
                "rationale": "Standard boiling point at 1 atm.",
            },
            {
                "index": 1,
                "verifier": "fact",
                "status": "completed",
                "triage": "review",
                "statement": "Private internal figure.",
                "verdict": "Insufficient evidence",
                "confidence": "medium",
                "rationale": "No public record available.",
            },
        ],
        stats={"completed": 2, "failed": 0, "unchecked": 0, "sources": 6, "domains": 4},
        warnings=[
            {"code": "partial_sources", "verifier": "fact", "message": "One source timed out."},
            {"code": "run_notice", "verifier": None, "message": "Checked in fallback mode."},
            {"code": "blank_code", "verifier": None, "message": ""},
        ],
    )
    text = _render(body)
    assert "Supported" in text
    assert "Insufficient evidence" in text
    assert "/10" not in text
    assert "Warning: fact: One source timed out." in text
    assert "Warning: Checked in fallback mode." in text
    assert "blank_code" not in text
    assert "6 sources · 4 domains" in text

    body_zr = dict(body, stats={"completed": 1, "failed": 0, "unchecked": 0, "sources": 1, "domains": None})
    text_zr = _render(body_zr)
    assert "1 source\n" in text_zr and "domain" not in text_zr

    text_empty = _render(
        dict(
            _COMPLETED,
            findings=[],
            stats={"completed": 0, "failed": 0, "unchecked": 1, "sources": 3, "domains": 2},
            warnings=[{"code": "unchecked_item", "verifier": "fact", "message": "Item could not be checked."}],
        )
    )
    assert "Warning: fact: Item could not be checked." in text_empty
    assert "No findings returned." in text_empty
    assert "3 sources · 2 domains" in text_empty


def test_cli_check_rejects_over_20_statements() -> None:
    stmts = [f"Statement {i}." for i in range(21)]
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        post = r.post("/check").respond(200, json=_COMPLETED)
        res = _invoke("--json", "check", *stmts)
    assert res.exit_code == 2, res.output
    assert json.loads(res.stdout)["error"]["code"] == "invalid_usage"
    assert not post.called


def test_render_check_citation_details_and_markup_escaping() -> None:
    def _render(payload: dict[str, Any]) -> str:
        buf = io.StringIO()
        out = Output(json_mode=False, no_color=True)
        out.json_mode = False
        out.console = Console(file=buf, no_color=True, width=200, highlight=False)
        render_check(out, Check.model_validate(payload))
        return buf.getvalue()

    body = dict(
        _COMPLETED,
        verifier="citation",
        result="issues_found",
        findings=[
            {
                "index": 0,
                "verifier": "citation",
                "status": "completed",
                "triage": "fix",
                "statement": "See quote [sic] at [/docs] for the 2015 study.",
                "verdict": "Contradicted",
                "rationale": "The quoted excerpt does not appear in the source.",
                "citation": {
                    "cited": {
                        "reference": "Kucsko et al. (2015)",
                        "url": "https://doi.org/10.1038/nature12373",
                        "doi": "10.1038/nature12373",
                        "quotes": ["exact missing phrase"],
                    },
                    "source": {"url": "https://doi.org/10.1038/nature12373", "title": "Thermometry"},
                    "reason": "quote_not_in_source",
                    "snippet": "We demonstrate nanometre-scale thermometry [in vivo].",
                    "missing_quote": "exact missing phrase",
                    "registry": {
                        "differences": [{"field": "year", "cited": "2015", "registered": "2013"}],
                    },
                },
            },
            {
                "index": 1,
                "verifier": "citation",
                "status": "completed",
                "triage": "not_checked",
                "statement": "Paywalled claim [/closing].",
                "verdict": "Not checked",
                "citation": {
                    "cited": {"url": "https://paywalled.example/article"},
                    "reason": "login_required",
                },
            },
        ],
    )
    text = _render(body)
    assert "See quote [sic] at [/docs] for the 2015 study." in text
    assert "Paywalled claim [/closing]." in text
    assert "https://doi.org/10.1038/nature12373" in text
    assert "We demonstrate nanometre-scale thermometry [in vivo]." in text
    assert "exact missing phrase" in text
    assert "Your reference says 2015; the record says 2013." in text
    assert "The page needs a login." in text
