"""``lenz review`` CLI tests for canonical API version 2027-02-01."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from rich.console import Console
from typer.testing import CliRunner

from lenz_io import Lenz, ReviewFull
from lenz_io.cli import _run, app as app_mod, config as cfg, normalize_argv
from lenz_io.cli.app import app
from lenz_io.cli.render import Output
from lenz_io.cli.review import exit_code_for_review, render_review

BASE = "https://lenz.io/api/v1"
FIXTURES = Path(__file__).parent / "fixtures" / "contract"
runner = CliRunner()


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("LENZ_BASE_URL", raising=False)
    monkeypatch.setenv("LENZ_API_KEY", "lenz_test_key")
    monkeypatch.setattr(cfg, "config_path", lambda: tmp_path / "config.json")
    monkeypatch.setattr("lenz_io.client.time.sleep", lambda s: None)
    monkeypatch.setattr(_run, "build_client", lambda **kw: Lenz(api_key="lenz_test_key"))


@pytest.fixture()
def human(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Pretty(Output):
        def __init__(self, *, json_mode: bool, no_color: bool) -> None:
            super().__init__(json_mode=json_mode, no_color=True)
            self.json_mode = json_mode
            self.console = Console(file=None, no_color=True, width=200, highlight=False)

    monkeypatch.setattr(app_mod, "Output", _Pretty)


@pytest.fixture()
def draft(tmp_path: Path) -> str:
    path = tmp_path / "draft.md"
    path.write_text("The EU AI Act entered into force on 1 August 2024.\n", encoding="utf-8")
    return str(path)


def _serve(r: respx.Router, *states: str, post: str = "review_accepted.json") -> tuple[respx.Route, respx.Route]:
    receipt = dict(_load(post), review_id=_load(states[-1])["review_id"]) if states else _load(post)
    route_post = r.post("/review").respond(202, json=receipt)
    route_get = r.get(url__regex=r"/reviews/[0-9a-f]+$").mock(
        side_effect=[httpx.Response(200, json=_load(s)) for s in states]
    )
    return route_post, route_get


def _invoke(*args: str) -> Any:
    return runner.invoke(app, normalize_argv(list(args)))


# ── exit codes ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("fixture", "code"),
    [
        ("review_completed.json", 1),
        ("review_incomplete.json", 2),
        ("review_failed_no_claim.json", 2),
        ("review_failed_insufficient_credits.json", 2),
    ],
)
def test_exit_code_follows_result(draft: str, fixture: str, code: int) -> None:
    with respx.mock(base_url=BASE) as r:
        _serve(r, fixture)
        result = _invoke("review", draft, "--json")
    assert result.exit_code == code, result.output
    assert json.loads(result.stdout)["review_id"] == _load(fixture)["review_id"]


def test_clean_review_exits_zero(draft: str) -> None:
    clean = _load("review_completed.json")
    clean["result"] = "clean"
    clean["findings"] = []
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(202, json=_load("review_accepted.json"))
        r.get("/reviews/442b6aa9").respond(200, json=clean)
        result = _invoke("review", draft, "--json")
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize(
    ("result", "code"),
    [
        ("clean", 0),
        ("needs_review", 1),
        ("issues_found", 1),
        ("incomplete", 2),
        ("unchecked", 2),
        (None, 2),
        ("new", 2),
    ],
)
def test_exit_code_table(result: str | None, code: int) -> None:
    assert exit_code_for_review(ReviewFull(result=result)) == code


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (402, {"detail": "No credits.", "code": "no_credits"}),
        (401, {"detail": "Bad key."}),
        (429, {"detail": "Busy.", "code": "review_in_flight", "retry_after_seconds": 60}),
        (503, {"detail": "Down.", "code": "upstream_unavailable", "retry_after": 90}),
    ],
)
def test_errors_exit_two_never_one(draft: str, status: int, body: dict[str, Any]) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(status, json=body, headers={"Retry-After": "90"})
        result = _invoke("review", draft, "--json")
    assert result.exit_code == 2, result.output
    assert "error" in json.loads(result.stdout)


def test_timeout_exits_two_with_resume_command(draft: str, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [0.0]
    monkeypatch.setattr("lenz_io.client.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("lenz_io.client.time.sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    running = dict(_load("review_queued.json"), status="running")
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(202, json=_load("review_accepted.json"))
        r.get("/reviews/442b6aa9").respond(200, json=running)
        result = _invoke("review", draft, "--timeout", "30", "--json")
    assert result.exit_code == 2
    err = json.loads(result.stdout)["error"]
    assert err["code"] == "timeout"
    assert err["fix"] == "lenz review --resume 442b6aa9"


def test_no_key_exits_two(draft: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LENZ_API_KEY")
    result = _invoke("review", draft, "--json")
    assert result.exit_code == 2
    assert json.loads(result.stdout)["error"]["code"] == "no_api_key"


# ── inputs & flags ──────────────────────────────────────────────────────────


def test_reads_file_and_sends_canonical_flags(draft: str) -> None:
    with respx.mock(base_url=BASE) as r:
        post, _ = _serve(r, "review_completed.json")
        res = _invoke(
            "review",
            draft,
            "--max-checks",
            "25",
            "--verifier",
            "fact",
            "--verifier",
            "citation",
            "--context",
            "  EU law overview  ",
            "--exclude-sources",
            "example.com",
            "--language",
            "DE",
            "--json",
        )
    assert res.exit_code == 1, res.output
    body = json.loads(post.calls.last.request.content)
    assert body == {
        "text": "The EU AI Act entered into force on 1 August 2024.\n",
        "context": "EU law overview",
        "max_checks": 25,
        "verifiers": ["fact", "citation"],
        "language": "de",
        "visibility": "private",
        "exclude_sources": ["example.com"],
    }


def test_url_and_stdin_and_missing_file() -> None:
    with respx.mock(base_url=BASE) as r:
        post, _ = _serve(r, "review_completed.json")
        _invoke("review", "https://example.com/post", "--json")
    assert json.loads(post.calls.last.request.content)["text"] == "https://example.com/post"

    with respx.mock(base_url=BASE) as r:
        post2, _ = _serve(r, "review_completed.json")
        res = runner.invoke(app, normalize_argv(["review", "-", "--json"]), input="Piped draft.")
    assert res.exit_code == 1
    assert json.loads(post2.calls.last.request.content)["text"] == "Piped draft."

    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        post3 = r.post("/review")
        res_missing = _invoke("review", "drfat.md", "--json")
    assert res_missing.exit_code == 2 and not post3.called


def test_binary_file_upload_and_export(tmp_path: Path) -> None:
    pdf = tmp_path / "draft.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake pdf")
    out_docx = tmp_path / "annotated.docx"
    with respx.mock(base_url=BASE) as r:
        post = r.post("/review/file").respond(202, json=_load("review_accepted.json"))
        r.get("/reviews/442b6aa9").respond(200, json=_load("review_completed.json"))
        r.get("/reviews/442b6aa9/export").respond(
            200,
            content=b"PK\x03\x04annotated",
            headers={"Content-Disposition": 'attachment; filename="annotated.docx"'},
        )
        res = _invoke("review", str(pdf), "--start-page", "1", "--end-page", "3", "--export", str(out_docx), "--json")
    assert res.exit_code == 1, res.output
    assert b'name="start_page"\r\n\r\n1' in post.calls.last.request.content
    assert out_docx.read_bytes() == b"PK\x03\x04annotated"


def test_issues_json_uses_triage_filter_and_detach_resume(draft: str, human: None) -> None:
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(202, json=_load("review_accepted.json"))
        get = r.get("/reviews/442b6aa9").mock(
            side_effect=[
                httpx.Response(200, json=_load("review_completed.json")),
                httpx.Response(200, json=_load("review_completed.json")),
            ]
        )
        res_issues = _invoke("review", draft, "--issues", "--json")
    assert res_issues.exit_code == 1
    assert get.calls.last.request.url.params.get_list("triage") == ["fix", "review", "not_checked"]

    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        _, get_det = _serve(r, "review_completed.json")
        res_det_j = _invoke("review", draft, "--detach", "--json")
        res_det_h = _invoke("review", draft, "--detach")
    assert res_det_j.exit_code == 0 and json.loads(res_det_j.stdout) == {"status": "submitted", "review_id": "442b6aa9"}
    assert "lenz review --resume 442b6aa9" in res_det_h.stdout
    assert not get_det.called

    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        post_res, get_res = _serve(r, "review_queued.json", "review_completed.json")
        res_resume = _invoke("review", "--resume", "442b6aa9", "--json")
    assert res_resume.exit_code == 1 and not post_res.called and get_res.call_count == 2

    assert _invoke("review", draft, "--resume", "442b6aa9", "--json").exit_code == 2


# ── human render ────────────────────────────────────────────────────────────


def _render_body(body: dict[str, Any], *, issues_only: bool = False) -> str:
    buf = io.StringIO()
    out = Output(json_mode=False, no_color=True)
    out.json_mode = False
    out.console = Console(file=buf, no_color=True, width=200, highlight=False)
    render_review(out, ReviewFull.model_validate(body), issues_only=issues_only)
    return buf.getvalue()


def test_human_render_unified_verdicts_markup_escaping_and_no_scores() -> None:
    body = _load("review_completed.json")
    body["findings"][0]["rationale"] = "A [bold]tag[/bold] in page text."
    text = _render_body(body)
    assert "Review 442b6aa9: issues found" in text
    assert "Contradicted (high)" in text
    assert "Partly contradicted" in text
    assert "Insufficient evidence (medium)" in text
    assert "Suggested rewrite:" in text
    assert "A [bold]tag[/bold] in page text." in text
    assert "15 sources · 6 domains" in text
    assert "1 statement left unchecked" in text or "1 unchecked" in text
    assert "/10" not in text

    text_issues = _render_body(_load("review_incomplete.json"), issues_only=True)
    assert "incomplete" in text_issues
    assert "Check failed:" in text_issues

    text_failed = _render_body(_load("review_failed_no_claim.json"))
    assert "unchecked" in text_failed and "Failed:" in text_failed


def test_issues_json_with_incomplete_review_includes_failed_findings(draft: str) -> None:
    incomplete = _load("review_incomplete.json")
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(202, json=_load("review_accepted.json"))
        get = r.get("/reviews/442b6aa9").mock(
            side_effect=[httpx.Response(200, json=incomplete), httpx.Response(200, json=incomplete)]
        )
        res = _invoke("review", draft, "--issues", "--json")
    assert res.exit_code == 2, res.output
    assert get.calls.last.request.url.params.get_list("triage") == ["fix", "review", "not_checked"]
    parsed = json.loads(res.stdout)
    failed_findings = [f for f in parsed["findings"] if f["status"] == "failed"]
    assert len(failed_findings) == 1
    assert failed_findings[0]["triage"] == "not_checked"


def test_cancelled_review_issues_render_never_prints_no_issues() -> None:
    cancelled = _load("cancel_review_cancelled.json")
    text = _render_body(cancelled, issues_only=True)
    assert "Cancelled." in text
    assert "No issues." not in text

    clean = dict(_load("review_completed.json"), result="clean", findings=[])
    assert "No issues." in _render_body(clean, issues_only=True)


@pytest.mark.parametrize(
    "extra_args",
    [
        ("--max-checks", "10"),
        ("--language", "de"),
        ("--detach",),
    ],
)
def test_resume_rejects_submit_only_flags(extra_args: tuple[str, ...]) -> None:
    res = _invoke("review", "--resume", "rev_1", *extra_args, "--json")
    assert res.exit_code == 2, res.output
    assert json.loads(res.stdout)["error"]["code"] == "invalid_usage"
