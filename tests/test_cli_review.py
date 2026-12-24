"""``lenz review``: exit codes from the review's outcome, the three ways to hand
it a draft, ``--issues``, ``--json``, ``--detach`` / ``--resume``, and the
final render.

The client is the real SDK client with only the network stubbed (respx), so
the CLI is tested against the recorded server bodies it will actually read.
"""

from __future__ import annotations

import io
import json
from pathlib import Path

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


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.delenv("LENZ_BASE_URL", raising=False)
    monkeypatch.setenv("LENZ_API_KEY", "lenz_test_key")
    monkeypatch.setattr(cfg, "config_path", lambda: tmp_path / "config.json")
    monkeypatch.setattr("lenz_io.client.time.sleep", lambda s: None)
    monkeypatch.setattr(_run, "build_client", lambda **kw: Lenz(api_key="lenz_test_key"))


@pytest.fixture()
def human(monkeypatch):
    """Pretty output even though CliRunner's stdout is not a terminal."""

    class _Pretty(Output):
        def __init__(self, *, json_mode: bool, no_color: bool) -> None:
            super().__init__(json_mode=json_mode, no_color=True)
            self.json_mode = json_mode
            self.console = Console(file=None, no_color=True, width=200, highlight=False)

    monkeypatch.setattr(app_mod, "Output", _Pretty)


@pytest.fixture()
def draft(tmp_path):
    path = tmp_path / "draft.md"
    path.write_text("The EU AI Act entered into force on 1 August 2024.\n", encoding="utf-8")
    return str(path)


def _serve(r, *states: str, post: str = "review_accepted.json"):
    # The receipt names the review the last state belongs to, as the API would.
    receipt = dict(_load(post), review_id=_load(states[-1])["review_id"]) if states else _load(post)
    route_post = r.post("/review").respond(202, json=receipt)
    route_get = r.get(url__regex=r"/reviews/[0-9a-f]+$").mock(
        side_effect=[httpx.Response(200, json=_load(s)) for s in states]
    )
    return route_post, route_get


def _invoke(*args: str):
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
def test_exit_code_follows_the_outcome(draft, fixture, code):
    with respx.mock(base_url=BASE) as r:
        _serve(r, fixture)
        result = _invoke("review", draft, "--json")
    assert result.exit_code == code, result.output
    assert json.loads(result.stdout)["review_id"] == _load(fixture)["review_id"]


def test_clean_review_exits_zero(draft):
    clean = _load("review_completed.json")
    clean["outcome"] = "clean"
    clean["issues"] = []
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(202, json=_load("review_accepted.json"))
        r.get("/reviews/442b6aa9").respond(200, json=clean)
        result = _invoke("review", draft, "--json")
    assert result.exit_code == 0, result.output


def test_deprecated_depth_flag_is_silent_noop(draft):
    clean = _load("review_completed.json")
    clean["outcome"] = "clean"
    clean["issues"] = []
    with respx.mock(base_url=BASE) as r:
        route_post = r.post("/review").respond(202, json=_load("review_accepted.json"))
        r.get("/reviews/442b6aa9").respond(200, json=clean)
        result = _invoke("review", draft, "--depth", "low", "--json")
    assert result.exit_code == 0, result.output
    body = json.loads(route_post.calls.last.request.content)
    assert "depth" not in body
    assert "depth" not in body.get("escalate", {})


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
def test_exit_code_table(result, code):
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
def test_errors_exit_two_never_one(draft, status, body):
    # 1 means "issues found": a CI step must not read an outage or a bad key
    # as a draft with issues, nor any of them as clean.
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(status, json=body, headers={"Retry-After": "90"})
        result = _invoke("review", draft, "--json")
    assert result.exit_code == 2, result.output
    assert "error" in json.loads(result.stdout)


def test_timeout_exits_two_with_the_resume_command(draft, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("lenz_io.client.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("lenz_io.client.time.sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(202, json=_load("review_accepted.json"))
        r.get("/reviews/442b6aa9").respond(200, json=_load("review_verifying.json"))
        result = _invoke("review", draft, "--timeout", "30", "--json")
    assert result.exit_code == 2
    err = json.loads(result.stdout)["error"]
    assert err["code"] == "timeout"
    assert err["fix"] == "lenz review --resume 442b6aa9"


def test_no_key_exits_two(draft, monkeypatch):
    monkeypatch.delenv("LENZ_API_KEY")
    result = _invoke("review", draft, "--json")
    assert result.exit_code == 2
    assert json.loads(result.stdout)["error"]["code"] == "no_api_key"


# ── input ───────────────────────────────────────────────────────────────────


def test_reads_the_file_and_sends_the_flags(draft):
    with respx.mock(base_url=BASE) as r:
        post, _ = _serve(r, "review_completed.json")
        _invoke("review", draft, "--max-verifications", "2", "--json")
    body = json.loads(post.calls.last.request.content)
    assert body["text"] == "The EU AI Act entered into force on 1 August 2024.\n"
    assert body["escalate"] == {"max_verifications": 2, "max_citations": 20}


def test_default_submit_checks_20_citations_and_nothing_else(draft):
    # The CLI's own default: the draft's sources are checked unless told
    # otherwise. Every other knob is left to the server.
    with respx.mock(base_url=BASE) as r:
        post, _ = _serve(r, "review_completed.json")
        _invoke("review", draft, "--json")
    assert json.loads(post.calls.last.request.content)["escalate"] == {"max_citations": 20}


def test_a_url_is_sent_as_the_text():
    with respx.mock(base_url=BASE) as r:
        post, _ = _serve(r, "review_completed.json")
        _invoke("review", "https://example.com/post", "--json")
    assert json.loads(post.calls.last.request.content)["text"] == "https://example.com/post"


def test_stdin(monkeypatch):
    with respx.mock(base_url=BASE) as r:
        post, _ = _serve(r, "review_completed.json")
        result = runner.invoke(app, normalize_argv(["review", "-", "--json"]), input="Piped draft.")
    assert result.exit_code == 1
    assert json.loads(post.calls.last.request.content)["text"] == "Piped draft."


def test_a_missing_file_is_refused_not_sent():
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        post = r.post("/review")
        result = _invoke("review", "drfat.md", "--json")
    assert result.exit_code == 2
    assert not post.called
    assert json.loads(result.stdout)["error"]["code"] == "no_input"


# ── --issues, --detach, --resume ────────────────────────────────────────────


def test_issues_json_is_the_servers_issues_view(draft):
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(202, json=_load("review_accepted.json"))
        get = r.get("/reviews/442b6aa9").mock(
            side_effect=[
                httpx.Response(200, json=_load("review_completed.json")),
                httpx.Response(200, json=_load("review_completed_issues.json")),
            ]
        )
        result = _invoke("review", draft, "--issues", "--json")
    assert result.exit_code == 1
    out = json.loads(result.stdout)
    assert out["view"] == "issues" and "claims" not in out
    assert get.calls.last.request.url.params["view"] == "issues"


def test_detach_prints_the_review_id_and_does_not_poll(draft):
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        _, get = _serve(r, "review_completed.json")
        result = _invoke("review", draft, "--detach", "--json")
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {"status": "submitted", "review_id": "442b6aa9"}
    assert not get.called


def test_detach_human(draft, human):
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        _serve(r, "review_completed.json")
        result = _invoke("review", draft, "--detach")
    assert "lenz review --resume 442b6aa9" in result.stdout


def test_resume_reads_without_submitting():
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        post, get = _serve(r, "review_verifying.json", "review_completed.json")
        result = _invoke("review", "--resume", "442b6aa9", "--json")
    assert result.exit_code == 1
    assert not post.called and get.call_count == 2


def test_resume_with_a_draft_is_refused(draft):
    result = _invoke("review", draft, "--resume", "442b6aa9", "--json")
    assert result.exit_code == 2


# ── the human render ────────────────────────────────────────────────────────


def _render(fixture: str, *, issues_only: bool = False) -> str:
    buf = io.StringIO()
    out = Output(json_mode=False, no_color=True)
    out.json_mode = False
    out.console = Console(file=buf, no_color=True, width=200, highlight=False)
    render_review(out, ReviewFull.model_validate(_load(fixture)), issues_only=issues_only)
    return buf.getvalue()


def _canonical_completed_review(**overrides: object) -> dict:
    """A canonical review body with zero deprecated fields (`outcome`, `summary`, `claims`, etc.)."""
    body: dict = {
        "review_id": "442b6aa9",
        "view": "full",
        "status": "completed",
        "result": "issues_found",
        "policy": {"max_checks": 30},
        "stats": {
            "triage": {"fix": 2, "review": 0, "ok": 2, "not_checked": 0},
            "completed": 4,
            "failed": 0,
            "unchecked": 0,
            "sources": None,
            "domains": None,
        },
        "credits": {"charged": 14},
        "warnings": [],
        "findings": [
            {
                "index": 0,
                "verifier": "fact",
                "status": "completed",
                "triage": "fix",
                "statement": "The EU AI Act entered into force in March 2024.",
                "verdict": "Inaccurate",
                "confidence": "high",
                "rationale": "The EU AI Act entered into force on 1 August 2024.",
                "suggestion": {"rewrite": "The EU AI Act entered into force on 1 August 2024."},
                "fact": {"url": "https://lenz.io/c/eu-ai-act-entry-into-force-march-2024-c9b769e1"},
            },
            {
                "index": 1,
                "verifier": "fact",
                "status": "completed",
                "triage": "ok",
                "statement": "Regulation (EU) 2024/1689 is the EU AI Act.",
                "verdict": "Accurate",
                "confidence": "high",
                "rationale": "Confirmed by the Official Journal of the European Union.",
            },
            {
                "index": 2,
                "verifier": "fact",
                "status": "completed",
                "triage": "ok",
                "statement": "The EU AI Act establishes risk tiers for AI systems.",
                "verdict": "Accurate",
                "confidence": "high",
            },
            {
                "index": 3,
                "verifier": "fact",
                "status": "completed",
                "triage": "fix",
                "statement": "About 40% of European companies had started AI Act compliance work by the end of 2024.",
                "verdict": "Inaccurate",
                "confidence": "medium",
                "rationale": "EY reported 28% full compliance among surveyed organizations.",
                "fact": {"url": "https://lenz.io/c/european-companies-ai-act-compliance-2024-86ea9355"},
            },
        ],
    }
    body.update(overrides)
    return body


def test_full_render_lists_every_claim_with_its_final_verdict():
    text = _render_body(_canonical_completed_review())
    assert text.startswith("Review 442b6aa9: issues found — 4 completed, 2 issues · 14 checks charged\n")
    assert "[1/4] The EU AI Act entered into force in March 2024." in text
    assert "Inaccurate (high) · fact check" in text
    assert "Accurate (high) · fact check" in text
    assert "Inaccurate (medium) · fact check" in text
    assert "EY reported 28% full compliance among surveyed organizations." in text
    assert "Suggested rewrite: The EU AI Act entered into force on 1 August 2024." in text
    assert "https://lenz.io/c/european-companies-ai-act-compliance-2024-86ea9355" in text
    assert "has not been verified itself" in text
    assert "`lenz check`" in text


def test_full_render_shows_where_the_draft_first_makes_each_claim():
    body = _canonical_completed_review()
    body["findings"][0]["positions"] = [
        {"start": 2, "end": 49, "text": "The EU AI Act entered into force in March 2024."}
    ]
    text = _render_body(body)
    assert "[1/4] The EU AI Act entered into force in March 2024. · at 2-49\n" in text
    assert " · at " not in _render_body(_canonical_completed_review())


def test_a_url_review_prints_no_span():
    """A URL draft's positions carry the passage but no offsets: no suffix."""
    body = _canonical_completed_review()
    body["findings"][0]["positions"] = [{"start": None, "end": None, "text": "The EU AI Act entered into force."}]
    text = _render_body(body)
    assert "[1/4] The EU AI Act entered into force in March 2024.\n" in text
    assert " · at " not in text


def test_issues_render_shows_quick_issues_and_failures():
    body = _canonical_completed_review(
        result="incomplete",
        stats={
            "triage": {"fix": 2, "review": 1, "ok": 0, "not_checked": 0},
            "completed": 3,
            "failed": 1,
            "unchecked": 0,
        },
        findings=[
            {
                "index": 0,
                "verifier": "fact",
                "status": "completed",
                "triage": "fix",
                "statement": "Claim one.",
                "verdict": "Mostly inaccurate",
                "confidence": "medium",
                "rationale": "Contradicted by official data.",
            },
            {
                "index": 1,
                "verifier": "fact",
                "status": "failed",
                "statement": "Claim two.",
                "failure": {"code": "timeout", "hint": "The quick check ran out of time."},
            },
            {
                "index": 2,
                "verifier": "fact",
                "status": "completed",
                "triage": "review",
                "statement": "Claim three.",
                "verdict": "Mixed",
                "confidence": "low",
                "rationale": "Evidence is ambiguous.",
            },
            {
                "index": 3,
                "verifier": "fact",
                "status": "completed",
                "triage": "fix",
                "statement": "Claim four.",
                "verdict": "Inaccurate",
                "confidence": "high",
            },
        ],
    )
    text = _render_body(body, issues_only=True)
    assert "incomplete" in text
    assert "Mostly inaccurate (medium) · fact check" in text
    assert "Check failed: The quick check ran out of time." in text
    assert "Needs review" in text
    assert [text.count(f"[{n}/4]") for n in (1, 2, 3, 4)] == [1, 1, 1, 1]


def test_failed_review_render_says_why():
    text = _render("review_failed_no_claim.json")
    assert "unchecked" in text
    assert "Failed: The input requests a short poem" in text


def test_model_text_is_not_read_as_markup():
    body = _canonical_completed_review()
    body["findings"][0]["rationale"] = "A [bold]tag[/bold] in page text."
    buf = io.StringIO()
    out = Output(json_mode=False, no_color=True)
    out.json_mode = False
    out.console = Console(file=buf, no_color=True, width=200, highlight=False)
    render_review(out, ReviewFull.model_validate(body))
    assert "A [bold]tag[/bold] in page text." in buf.getvalue()


def test_human_run_prints_the_final_view(draft, human):
    canonical = _canonical_completed_review()
    receipt = dict(_load("review_accepted.json"), review_id="442b6aa9")
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(202, json=receipt)
        r.get("/reviews/442b6aa9").mock(
            side_effect=[
                httpx.Response(200, json=_load("review_queued.json")),
                httpx.Response(200, json=canonical),
            ]
        )
        result = _invoke("review", draft)
    assert result.exit_code == 1, result.output
    assert "Suggested rewrite:" in result.stdout


def test_progress_view_renders_every_state():
    from lenz_io.cli.review import render_progress

    console = Console(file=io.StringIO(), no_color=True, width=200)
    console.print(render_progress(None))
    console.print(render_progress(ReviewFull.model_validate(_load("review_queued.json"))))
    in_flight = _canonical_completed_review(
        status="verifying",
        progress={"message": "Checking statements…", "completed": 2, "total": 4},
        findings=[
            {
                "index": 0,
                "verifier": "fact",
                "status": "completed",
                "triage": "fix",
                "statement": "Claim A.",
                "verdict": "Inaccurate",
                "confidence": "high",
            },
            {
                "index": 1,
                "verifier": "fact",
                "status": "failed",
                "statement": "Claim B.",
                "failure": {"code": "timeout"},
            },
        ],
    )
    console.print(render_progress(ReviewFull.model_validate(in_flight)))
    console.print(render_progress(ReviewFull.model_validate(_canonical_completed_review())))
    text = console.file.getvalue()
    assert "Reading the draft…" in text
    assert "Checking statements… (2/4)" in text
    assert "check failed" in text
    assert "(timeout)" not in text


def test_a_poll_error_after_submit_names_the_resume_command(draft):
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(202, json=_load("review_accepted.json"))
        r.get("/reviews/442b6aa9").respond(404, json={"detail": "Review not found.", "code": "not_found"})
        result = _invoke("review", draft, "--json")
    assert result.exit_code == 2
    assert "lenz review --resume 442b6aa9" in json.loads(result.stdout)["error"]["fix"]


def test_ctrl_c_during_submit_exits_130(draft, monkeypatch):
    def interrupted(*a, **kw):
        raise KeyboardInterrupt

    monkeypatch.setattr(Lenz, "review", interrupted)
    result = _invoke("review", draft, "--json")
    assert result.exit_code == 130


def test_markup_in_a_confidence_value_is_printed_not_parsed():
    body = _canonical_completed_review()
    body["findings"][3]["confidence"] = "[/bold]"
    buf = io.StringIO()
    out = Output(json_mode=False, no_color=True)
    out.json_mode = False
    out.console = Console(file=buf, no_color=True, width=200, highlight=False)
    render_review(out, ReviewFull.model_validate(body))
    assert "Inaccurate ([/bold]) · fact check" in buf.getvalue()


@pytest.mark.parametrize(
    ("body", "summary"),
    [
        (
            _canonical_completed_review(
                result="incomplete",
                stats={
                    "triage": {"fix": 3, "review": 0, "ok": 0, "not_checked": 0},
                    "completed": 3,
                    "failed": 1,
                    "unchecked": 0,
                },
            ),
            "3 completed, 3 issues, 1 failed",
        ),
        (
            _canonical_completed_review(
                result="unchecked",
                stats={
                    "triage": {"fix": 0, "review": 0, "ok": 0, "not_checked": 0},
                    "completed": 0,
                    "failed": 0,
                    "unchecked": 4,
                },
                findings=[],
            ),
            "4 unchecked",
        ),
        (_load("review_failed_no_claim.json"), "no claims checked"),
    ],
)
def test_summary_counts_every_claim(body, summary):
    assert summary in _render_body(body).splitlines()[0]


def test_no_line_carries_trailing_spaces():
    for body in (_canonical_completed_review(), _load("review_failed_no_claim.json")):
        for line in _render_body(body).splitlines():
            assert line == line.rstrip(), repr(line)


# ── --max-citations ─────────────────────────────────────────────────────────


def test_max_citations_is_sent_inside_escalate(draft):
    with respx.mock(base_url=BASE) as r:
        post, _ = _serve(r, "review_citations_constructed.json")
        _invoke("review", draft, "--max-citations", "10", "--json")
    body = json.loads(post.calls.last.request.content)
    assert body["escalate"] == {"max_citations": 10}
    assert "citations" not in body


def test_max_citations_zero_sends_no_citation_check(draft):
    with respx.mock(base_url=BASE) as r:
        post, _ = _serve(r, "review_completed.json")
        _invoke("review", draft, "--max-citations", "0", "--json")
    assert "escalate" not in json.loads(post.calls.last.request.content)


def test_the_sdk_default_checks_no_citation():
    # Only the CLI turns citations on: the library's review() sends nothing.
    import inspect

    assert inspect.signature(Lenz.review).parameters["max_citations"].default is None


def test_the_citations_flag_is_gone(draft):
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        post, _ = _serve(r, "review_completed.json")
        result = _invoke("review", draft, "--citations", "--json")
    assert result.exit_code == 2
    assert not post.called


@pytest.mark.parametrize("value", ["-1", "21"])
def test_max_citations_out_of_range_is_refused(draft, value):
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        post, _ = _serve(r, "review_completed.json")
        result = _invoke("review", draft, "--max-citations", value, "--json")
    assert result.exit_code == 2
    assert not post.called


@pytest.mark.parametrize(("outcome", "code"), [("issues_found", 1), ("incomplete", 2), ("clean", 0)])
def test_a_citation_outcome_sets_the_exit_code_like_a_claim_one(draft, outcome, code):
    body = _load("review_citations_constructed.json")
    body["outcome"] = outcome
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(202, json=dict(_load("review_accepted.json"), review_id=body["review_id"]))
        r.get(f"/reviews/{body['review_id']}").respond(200, json=body)
        result = _invoke("review", draft, "--max-citations", "10", "--json")
    assert result.exit_code == code, result.output


def _canonical_citation_findings_review(**overrides: object) -> dict:
    body: dict = {
        "review_id": "cit_rev_1",
        "view": "full",
        "status": "completed",
        "result": "issues_found",
        "policy": {"max_checks": 10},
        "stats": {
            "triage": {"fix": 4, "review": 1, "ok": 1, "not_checked": 1},
            "completed": 7,
            "failed": 1,
            "unchecked": 2,
        },
        "credits": {"charged": 7},
        "findings": [
            {
                "index": 0,
                "verifier": "citation",
                "status": "completed",
                "triage": "fix",
                "statement": "Unemployment fell to 4.1% in 2024, according to a report from the ministry.",
                "verdict": "Contradicted",
                "confidence": "high",
                "rationale": "The report gives 4.6% for 2024; the draft says 4.1%.",
                "citation": {
                    "cited": {"url": "https://example.gov/report-2024"},
                    "snippet": "The unemployment rate averaged 4.6% in 2024, down from 4.9%.",
                    "reason": "contradicted",
                },
            },
            {
                "index": 1,
                "verifier": "citation",
                "status": "completed",
                "triage": "fix",
                "statement": "The report said it was 'the best in a decade'.",
                "verdict": "Unsupported",
                "rationale": "Quote not found in the cited page.",
                "citation": {
                    "cited": {"url": "https://example.gov/report-2024", "quotes": ["the best in a decade"]},
                    "missing_quote": "the best in a decade",
                    "reason": "quote_not_in_source",
                },
            },
            {
                "index": 2,
                "verifier": "citation",
                "status": "completed",
                "triage": "fix",
                "statement": "Smith (2015) studied rainfall.",
                "verdict": "Contradicted",
                "citation": {
                    "cited": {"doi": "10.1000/xyz"},
                    "reason": "metadata_mismatch",
                    "registry": {"differences": [{"field": "year", "cited": "2015", "registered": "2013"}]},
                },
            },
            {
                "index": 3,
                "verifier": "citation",
                "status": "completed",
                "triage": "not_checked",
                "statement": "Video claim.",
                "verdict": "Not checked",
                "citation": {
                    "cited": {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
                    "reason": "unsupported_site",
                },
            },
            {
                "index": 4,
                "verifier": "citation",
                "status": "failed",
                "statement": "Timed-out source.",
                "citation": {"cited": {"url": "https://example.org/slow"}},
                "failure": {"code": "timeout", "hint": "Source fetch timed out."},
            },
        ],
        "unchecked": [
            {"verifier": "citation", "index": 5, "statement": "Extra cite.", "citation": "https://example.org/extra"},
        ],
    }
    body.update(overrides)
    return body


def test_citation_render_findings_and_unchecked():
    text = _render_body(_canonical_citation_findings_review())
    assert "Contradicted (high) · citation" in text
    assert "Unemployment fell to 4.1% in 2024, according to a report from the ministry." in text
    assert "https://example.gov/report-2024" in text
    assert "The source says:" in text
    assert "The unemployment rate averaged 4.6% in 2024, down from 4.9%." in text
    assert "The report gives 4.6% for 2024; the draft says 4.1%." in text
    assert "These quoted words were not found in the source:" in text
    assert "\u201cthe best in a decade\u201d" in text
    assert "Your reference says 2015; the record says 2013." in text
    assert "doi:10.1000/xyz" in text
    assert "Lenz does not read this site." in text
    assert "https://www.youtube.com/watch?v=dQw4w9WgXcQ" in text
    assert "Check failed: Source fetch timed out." in text
    assert "1 more citation was found but not checked. (limit: 10)" in text


def test_a_reference_whose_page_is_another_work_shows_the_pages_title():
    body = _canonical_citation_findings_review(
        findings=[
            {
                "index": 0,
                "verifier": "citation",
                "status": "completed",
                "triage": "fix",
                "statement": "Wrong page.",
                "verdict": "Contradicted",
                "citation": {
                    "cited": {"reference": "Jones (2020)"},
                    "source": {"title": "Annual rainfall in the Sahel, 1950 to 2020"},
                    "reason": "metadata_mismatch",
                    "registry": {"differences": []},
                },
            }
        ]
    )
    text = _render_body(body)
    assert "The page at this address is titled:" in text
    assert "\u201cAnnual rainfall in the Sahel, 1950 to 2020\u201d" in text
    assert "the record says" not in text


def test_citation_render_issues_only_view_keeps_the_citations():
    text = _render_body(_canonical_citation_findings_review(), issues_only=True)
    assert "Contradicted (high) · citation" in text
    assert "No issues." not in text


def test_a_review_without_citations_renders_as_before():
    assert "citation" not in _render_body(_canonical_completed_review()).lower()


def test_citation_text_is_not_read_as_markup():
    body = _canonical_citation_findings_review()
    body["findings"][0]["citation"]["snippet"] = "A [bold]tag[/bold] in page text."
    buf = io.StringIO()
    out = Output(json_mode=False, no_color=True)
    out.json_mode = False
    out.console = Console(file=buf, no_color=True, width=200, highlight=False)
    render_review(out, ReviewFull.model_validate(body))
    assert "A [bold]tag[/bold] in page text." in buf.getvalue()


def test_links_only_review_sends_max_assessments_zero(draft):
    with respx.mock(base_url=BASE) as r:
        post, _ = _serve(r, "review_citations_constructed.json")
        result = _invoke("review", draft, "--max-citations", "20", "--max-assessments", "0", "--json")
    assert result.exit_code == 2, result.output  # the fixture's outcome is incomplete
    body = json.loads(post.calls.last.request.content)
    assert body["escalate"] == {"max_assessments": 0, "max_citations": 20}


@pytest.mark.parametrize("value", ["5", "50", "100", "200"])
def test_max_assessments_is_sent(draft, value):
    with respx.mock(base_url=BASE) as r:
        post, _ = _serve(r, "review_completed.json")
        result = _invoke("review", draft, "--max-assessments", value, "--json")
    assert result.exit_code == 1, result.output  # the fixture's outcome is issues_found
    assert json.loads(post.calls.last.request.content)["escalate"] == {
        "max_assessments": int(value),
        "max_citations": 20,
    }


@pytest.mark.parametrize("value", ["-1"])
def test_max_assessments_out_of_range_is_refused(draft, value):
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        post, _ = _serve(r, "review_completed.json")
        result = _invoke("review", draft, "--max-assessments", value, "--json")
    assert result.exit_code == 2
    assert not post.called


@pytest.mark.parametrize("value", ["0", "50", "100", "200"])
def test_max_checks_is_sent(draft, value):
    with respx.mock(base_url=BASE) as r:
        post, _ = _serve(r, "review_completed.json")
        result = _invoke("review", draft, "--max-checks", value, "--json")
    assert result.exit_code == 1, result.output
    assert json.loads(post.calls.last.request.content)["max_checks"] == int(value)


@pytest.mark.parametrize("value", ["-1"])
def test_max_checks_out_of_range_is_refused(draft, value):
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        post, _ = _serve(r, "review_completed.json")
        result = _invoke("review", draft, "--max-checks", value, "--json")
    assert result.exit_code == 2
    assert not post.called


def test_unchecked_found_line():
    from lenz_io.cli.review import unchecked_found_line

    def line(unchecked, max_checks=None):
        body = {
            "review_id": "rev_u",
            "status": "completed",
            "result": "clean",
            "policy": {"max_checks": max_checks},
            "unchecked": unchecked,
        }
        return unchecked_found_line(ReviewFull.model_validate(body))

    stmt = {"verifier": "fact", "index": 0, "statement": "A"}
    cit = {"verifier": "citation", "index": 1, "statement": "B", "citation": "https://example.org"}
    assert line([stmt, stmt, cit] + [cit] * 12) == "2 more statements and 13 more citations were found but not checked."
    assert line([cit]) == "1 more citation was found but not checked."
    assert line([stmt], max_checks=30) == "1 more statement was found but not checked. (limit: 30)"
    assert line([]) == "" and line(None) == ""


def test_a_long_link_is_never_hard_wrapped():
    body = _canonical_citation_findings_review()
    long_url = "https://example.org/" + "a" * 250
    body["findings"][0]["citation"]["cited"]["url"] = long_url
    buf = io.StringIO()
    out = Output(json_mode=False, no_color=True)
    out.json_mode = False
    out.console = Console(file=buf, no_color=True, width=80, highlight=False)
    render_review(out, ReviewFull.model_validate(body), issues_only=True)
    assert "  " + long_url + "\n" in buf.getvalue()


def test_the_issues_view_shows_needs_review_findings():
    body = _canonical_completed_review()
    body["findings"][1]["triage"] = "review"
    body["findings"][1]["confidence"] = "low"
    text = _render_body(body, issues_only=True)
    assert "Needs review" in text
    assert body["findings"][1]["statement"] in text[text.index("Needs review") :]


def test_the_issues_view_has_no_needs_review_section_without_one():
    assert "Needs review" not in _render_body(_canonical_completed_review(), issues_only=True)


def test_language_is_sent(draft):
    with respx.mock(base_url=BASE) as r:
        post, _ = _serve(r, "review_completed.json")
        _invoke("review", draft, "--language", "DE", "--json")
    assert json.loads(post.calls.last.request.content)["language"] == "de"


def test_no_language_sends_none(draft):
    with respx.mock(base_url=BASE) as r:
        post, _ = _serve(r, "review_completed.json")
        _invoke("review", draft, "--json")
    assert "language" not in json.loads(post.calls.last.request.content)


def _render_body(body: dict, *, issues_only: bool = False) -> str:
    buf = io.StringIO()
    out = Output(json_mode=False, no_color=True)
    out.json_mode = False
    out.console = Console(file=buf, no_color=True, width=200, highlight=False)
    render_review(out, ReviewFull.model_validate(body), issues_only=issues_only)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("args", "line"),
    [
        ((), "Checking claims and up to 20 citations…"),
        (("--max-citations", "5"), "Checking claims and up to 5 citations…"),
        (("--max-citations", "0"), "Checking claims…"),
        (("--max-assessments", "0"), "Checking up to 20 citations…"),
    ],
)
def test_the_run_opens_by_saying_what_it_checks(draft, human, args, line):
    with respx.mock(base_url=BASE) as r:
        _serve(r, "review_completed.json")
        result = _invoke("review", draft, *args)
    # `output` is stdout and stderr together, on every click version.
    assert line in result.output


def test_json_mode_prints_no_opening_line(draft):
    with respx.mock(base_url=BASE) as r:
        _serve(r, "review_completed.json")
        result = _invoke("review", draft, "--json")
    assert "Checking" not in result.output
    json.loads(result.stdout)


def test_help_states_the_citation_default_and_its_cost():
    result = runner.invoke(app, ["review", "--help"], env={"COLUMNS": "200"})
    assert "default 20" in result.stdout and "1 check per checked citation" in result.stdout


# ── "No Public Record" and the collapsed failure codes ──────────────────────


def test_a_quick_no_public_record_is_listed_as_an_issue():
    body = _canonical_completed_review(
        review_id="c41d7e02",
        stats={
            "triage": {"fix": 1, "review": 0, "ok": 1, "not_checked": 0},
            "completed": 2,
            "failed": 0,
            "unchecked": 0,
        },
        findings=[
            {
                "index": 0,
                "verifier": "fact",
                "status": "completed",
                "triage": "fix",
                "statement": "Internal metric reached 42%.",
                "verdict": "No Public Record",
                "confidence": "medium",
            },
            {
                "index": 1,
                "verifier": "fact",
                "status": "completed",
                "triage": "ok",
                "statement": "Water boils at 100 C.",
                "verdict": "Accurate",
                "confidence": "high",
            },
        ],
    )
    text = _render_body(body)
    assert text.splitlines()[0].startswith("Review c41d7e02: issues found — 2 completed, 1 issue")
    assert "No Public Record (medium) · fact check" in text
    assert "/10" not in text


def test_a_low_confidence_no_public_record_is_an_issue_not_a_second_look():
    body = _canonical_completed_review(
        findings=[
            {
                "index": 0,
                "verifier": "fact",
                "status": "completed",
                "triage": "fix",
                "statement": "Internal metric reached 42%.",
                "verdict": "No Public Record",
                "confidence": "low",
            }
        ],
    )
    text = _render_body(body, issues_only=True)
    assert text.count("No Public Record (low) · fact check") == 1
    assert "Needs review" not in text


def test_a_quick_no_public_record_exits_one(draft):
    with respx.mock(base_url=BASE) as r:
        _serve(r, "review_completed_quick_no_public_record.json")
        result = _invoke("review", draft, "--json")
    assert result.exit_code == 1, result.output


def test_a_link_the_review_could_not_read_says_so_and_what_to_send():
    text = _render("review_failed_page_unreadable.json")
    assert "Failed: The page asks for a login." in text
    assert "Paste the page's text instead." in text


def test_a_page_unreadable_failure_without_a_hint_still_says_it():
    body = _load("review_failed_page_unreadable.json")
    body["failure"]["hint"] = None
    text = _render_body(body)
    assert "Failed: The page at the link could not be read." in text
    assert "Paste the page's text instead." in text


def test_another_failure_prints_no_paste_advice():
    assert "Paste the page" not in _render("review_failed_no_claim.json")


def test_a_review_of_an_unreadable_link_exits_two(draft):
    with respx.mock(base_url=BASE) as r:
        _serve(r, "review_failed_page_unreadable.json")
        result = _invoke("review", draft, "--json")
    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout)["failure"]["code"] == "page_unreadable"


# ── plain words for what the server reports in codes ────────────────────────


def _failed_finding_body(failure: dict | None) -> dict:
    return _canonical_completed_review(
        result="incomplete",
        stats={
            "triage": {"fix": 0, "review": 0, "ok": 0, "not_checked": 0},
            "completed": 0,
            "failed": 1,
            "unchecked": 0,
        },
        findings=[
            {
                "index": 0,
                "verifier": "fact",
                "status": "failed",
                "statement": "A statement that could not be checked.",
                "failure": failure,
            }
        ],
    )


UNRESOLVED = {
    "code": "upstream_unavailable",
    "detail": "The reviewers did not reach an answer.",
    "hint": "The quick check ran out of time on this claim. Retry it; nothing was charged.",
    "failure_class": "upstream_unavailable",
    "retryable": True,
}


@pytest.mark.parametrize("issues_only", [False, True])
def test_a_failed_row_says_what_the_failure_says_it_is(issues_only):
    text = _render_body(_failed_finding_body(UNRESOLVED), issues_only=issues_only)
    assert "Check failed: The reviewers did not reach an answer." in text
    assert "ran out of time" not in text


@pytest.mark.parametrize("issues_only", [False, True])
def test_a_failed_row_without_a_detail_uses_the_hint(issues_only):
    failure = {k: v for k, v in UNRESOLVED.items() if k != "detail"}
    text = _render_body(_failed_finding_body(failure), issues_only=issues_only)
    assert "Check failed: The quick check ran out of time on this claim." in text


@pytest.mark.parametrize("issues_only", [False, True])
@pytest.mark.parametrize("failure", [None, {"code": "upstream_unavailable", "failure_class": "upstream_unavailable"}])
def test_a_failed_row_with_nothing_to_say_is_neutral_not_a_code(failure, issues_only):
    text = _render_body(_failed_finding_body(failure), issues_only=issues_only)
    assert "Check failed: Lenz could not check this just now. Try again." in text
    assert "upstream_unavailable" not in text


# ── File and Docx CLI support ───────────────────────────────────────────────


def test_review_binary_docx_file(tmp_path):
    docx_file = tmp_path / "report.docx"
    docx_file.write_bytes(b"PK\x03\x04fake docx content")

    with respx.mock(base_url=BASE) as r:
        post = r.post("/review/file").respond(
            202,
            json={"status": "queued", "review_id": "442b6aa9"},
        )
        r.get(f"{BASE}/reviews/442b6aa9").respond(200, json=_load("review_completed.json"))

        res = _invoke("review", str(docx_file))
        assert res.exit_code == 1  # review_completed.json outcome is issues_found
        assert post.called
        content = post.calls.last.request.content
        assert b'filename="report.docx"' in content


def test_review_binary_pdf_file(tmp_path):
    pdf_file = tmp_path / "memo.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 fake pdf content")

    with respx.mock(base_url=BASE) as r:
        post = r.post("/review/file").respond(
            202,
            json={"status": "queued", "review_id": "442b6aa9"},
        )
        r.get(f"{BASE}/reviews/442b6aa9").respond(200, json=_load("review_completed.json"))

        res = _invoke("review", str(pdf_file), "--start-page", "2", "--end-page", "5")
        assert res.exit_code == 1
        assert post.called
        content = post.calls.last.request.content
        assert b'filename="memo.pdf"' in content
        assert b'name="start_page"\r\n\r\n2' in content
        assert b'name="end_page"\r\n\r\n5' in content


def test_review_page_range_rejected_for_non_pdf(tmp_path):
    docx_file = tmp_path / "report.docx"
    docx_file.write_bytes(b"PK\x03\x04fake docx content")

    res = _invoke("review", str(docx_file), "--start-page", "1", "--end-page", "3", "--json")
    assert res.exit_code == 2
    assert json.loads(res.stdout)["error"]["code"] == "invalid_usage"


def test_review_page_range_invalid_order_rejected(tmp_path):
    pdf_file = tmp_path / "memo.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 fake pdf content")

    res = _invoke("review", str(pdf_file), "--start-page", "6", "--end-page", "2", "--json")
    assert res.exit_code == 2
    assert json.loads(res.stdout)["error"]["code"] == "invalid_usage"


@pytest.mark.parametrize(
    "ext,mime",
    [(".png", "image/png"), (".jpg", "image/jpeg"), (".jpeg", "image/jpeg"), (".webp", "image/webp")],
)
def test_review_binary_image_files(tmp_path, ext, mime):
    img_file = tmp_path / f"chart{ext}"
    img_file.write_bytes(b"fake image data")

    with respx.mock(base_url=BASE) as r:
        post = r.post("/review/file").respond(
            202,
            json={"status": "queued", "review_id": "442b6aa9"},
        )
        r.get(f"{BASE}/reviews/442b6aa9").respond(200, json=_load("review_completed.json"))

        res = _invoke("review", str(img_file))
        assert res.exit_code == 1
        assert post.called
        content = post.calls.last.request.content
        assert f'filename="chart{ext}"'.encode() in content
        assert f"Content-Type: {mime}".encode() in content


@pytest.mark.parametrize(
    "ext,mime",
    [
        (".mp3", "audio/mpeg"),
        (".m4a", "audio/mp4"),
        (".wav", "audio/wav"),
        (".ogg", "audio/ogg"),
        (".webm", "audio/webm"),
    ],
)
def test_review_binary_audio_files(tmp_path, ext, mime):
    audio_file = tmp_path / f"audio{ext}"
    audio_file.write_bytes(b"fake audio data")

    with respx.mock(base_url=BASE) as r:
        post = r.post("/review/file").respond(
            202,
            json={"status": "queued", "review_id": "442b6aa9"},
        )
        r.get(f"{BASE}/reviews/442b6aa9").respond(200, json=_load("review_completed.json"))

        res = _invoke("review", str(audio_file))
        assert res.exit_code == 1
        assert post.called
        content = post.calls.last.request.content
        assert f'filename="audio{ext}"'.encode() in content
        assert f"Content-Type: {mime}".encode() in content


def test_review_export_download_option(tmp_path):
    docx_file = tmp_path / "report.docx"
    docx_file.write_bytes(b"PK\x03\x04fake docx content")
    out_docx = tmp_path / "annotated.docx"

    with respx.mock(base_url=BASE) as r:
        post = r.post("/review/file").respond(
            202,
            json={"status": "queued", "review_id": "442b6aa9"},
        )
        r.get(f"{BASE}/reviews/442b6aa9").respond(200, json=_load("review_completed.json"))
        r.get(f"{BASE}/reviews/442b6aa9/export").respond(
            200,
            content=b"PK\x03\x04annotated docx downloaded",
            headers={"Content-Disposition": 'attachment; filename="annotated.docx"'},
        )

        res = _invoke("review", str(docx_file), "--export", str(out_docx))
        assert res.exit_code == 1
        assert out_docx.exists()
        assert out_docx.read_bytes() == b"PK\x03\x04annotated docx downloaded"
        # Verify suggest_edits=True was sent as a top-level multipart form field (not inside escalate)
        assert post.called
        content = post.calls.last.request.content
        assert b'name="suggest_edits"\r\n\r\ntrue' in content
        assert b'"suggest_edits":' not in content


def test_review_export_with_detach_fails(tmp_path):
    docx_file = tmp_path / "report.docx"
    docx_file.write_bytes(b"PK\x03\x04fake docx")
    out_docx = tmp_path / "out.docx"

    res = _invoke("review", str(docx_file), "--export", str(out_docx), "--detach")
    assert res.exit_code == 2
    assert "Cannot combine --export with --detach" in res.output


def test_review_export_unsupported_extension(tmp_path):
    docx_file = tmp_path / "report.docx"
    docx_file.write_bytes(b"PK\x03\x04fake docx")

    res = _invoke("review", str(docx_file), "--export", str(tmp_path / "out.pdf"))
    assert res.exit_code == 2
    assert "Unsupported --export extension" in res.output


def test_review_export_url_draft_fails():
    res = _invoke("review", "https://example.com/article", "--export", "out.docx")
    assert res.exit_code == 2
    assert "--export is not supported for URL drafts" in res.output


def test_review_export_overwriting_input_file(tmp_path):
    docx_file = tmp_path / "report.docx"
    docx_file.write_bytes(b"PK\x03\x04fake docx")

    res = _invoke("review", str(docx_file), "--export", str(docx_file))
    assert res.exit_code == 2
    assert "--export path must not overwrite the input draft file" in res.output


def test_review_empty_binary_file(tmp_path):
    empty_file = tmp_path / "empty.docx"
    empty_file.write_bytes(b"")

    res = _invoke("review", str(empty_file))
    assert res.exit_code == 2
    assert "File is empty:" in res.output
    assert "Pass a non-empty document or image file (.docx, .pdf, .png, .jpg, .webp)." in res.output


def test_review_export_nothing_to_mark(tmp_path):
    docx_file = tmp_path / "report.docx"
    docx_file.write_bytes(b"PK\x03\x04fake docx content")
    out_docx = tmp_path / "annotated.docx"

    clean = _load("review_completed.json")
    clean["outcome"] = "clean"
    clean["issues"] = []

    with respx.mock(base_url=BASE) as r:
        r.post("/review/file").respond(
            202,
            json={"status": "queued", "review_id": "442b6aa9"},
        )
        r.get(f"{BASE}/reviews/442b6aa9").respond(200, json=clean)
        r.get(f"{BASE}/reviews/442b6aa9/export").respond(
            409,
            json={"code": "nothing_to_mark", "detail": "No issues were flagged to mark in the export."},
        )

        res = _invoke("review", str(docx_file), "--export", str(out_docx))
        assert res.exit_code == 0
        assert "nothing to mark" in res.output.lower()
        assert not out_docx.exists()


def test_review_export_download_fails(tmp_path):
    docx_file = tmp_path / "report.docx"
    docx_file.write_bytes(b"PK\x03\x04fake docx content")
    out_docx = tmp_path / "annotated.docx"

    with respx.mock(base_url=BASE) as r:
        r.post("/review/file").respond(
            202,
            json={"status": "queued", "review_id": "442b6aa9"},
        )
        r.get(f"{BASE}/reviews/442b6aa9").respond(200, json=_load("review_completed.json"))
        r.get(f"{BASE}/reviews/442b6aa9/export").respond(
            500,
            json={"code": "internal", "detail": "Export generation failed."},
        )

        res = _invoke("review", str(docx_file), "--export", str(out_docx))
        assert res.exit_code == 2
        assert "Failed to export annotated document" in res.output


# ── unified progress, stats, and warnings rendering ─────────────────────────


def test_render_progress_uses_run_progress_message_and_counter():
    from lenz_io.cli.review import render_progress

    def _draw(body: dict) -> str:
        console = Console(file=io.StringIO(), no_color=True, width=200)
        console.print(render_progress(ReviewFull.model_validate(body)))
        return console.file.getvalue()

    # Before claims exist: message + completed/total when total > 0.
    queued = _load("review_queued.json")
    queued["progress"] = {"message": "Checking 5 statements…", "completed": 2, "total": 5}
    out = _draw(queued)
    assert "Checking 5 statements… (2/5)" in out

    # Message with total=None or total=0 omits the counter.
    queued["progress"] = {"message": "Reading the draft…", "completed": 0, "total": None}
    out_none = _draw(queued)
    assert "Reading the draft…" in out_none
    assert "(0/" not in out_none

    queued["progress"] = {"message": "Preparing…", "completed": 0, "total": 0}
    out_zero = _draw(queued)
    assert "Preparing…" in out_zero
    assert "(0/0)" not in out_zero

    # Empty message with positive total renders counter alone; completed clamps to total.
    queued["progress"] = {"message": "", "completed": 7, "total": 5}
    assert "5/5" in _draw(queued)

    # Populated findings table + progress header renders both and prints brackets literally.
    verifying = _canonical_completed_review(
        status="verifying",
        progress={"message": "Verifying [bold]claims[/bold]…", "completed": 2, "total": 4},
    )
    out_table = _draw(verifying)
    assert "Verifying [bold]claims[/bold]… (2/4)" in out_table
    assert "[1/4]" in out_table

    # Terminal review never shows a live progress spinner even if progress is present.
    settled = _canonical_completed_review(
        progress={"message": "Still checking…", "completed": 4, "total": 4},
    )
    out_settled = _draw(settled)
    assert "Still checking…" not in out_settled
    assert "[1/4]" in out_settled


def test_summary_line_includes_stats_sources_and_domains():
    body = _canonical_completed_review()
    body["stats"] = {
        "triage": {"fix": 2, "review": 0, "ok": 2, "not_checked": 0},
        "completed": 4,
        "failed": 0,
        "unchecked": 0,
        "sources": 14,
        "domains": 6,
    }
    first_line = _render_body(body).splitlines()[0]
    assert " · 14 sources · 6 domains · 14 checks charged" in first_line

    # Singular form.
    body["stats"] = {
        "triage": {"fix": 0, "review": 0, "ok": 1, "not_checked": 0},
        "completed": 1,
        "failed": 0,
        "unchecked": 0,
        "sources": 1,
        "domains": 1,
    }
    first_line_singular = _render_body(body).splitlines()[0]
    assert " · 1 source · 1 domain · 14 checks charged" in first_line_singular

    # Zero-retention case: domains is None -> omits domains cleanly.
    body["stats"] = {
        "triage": {"fix": 2, "review": 0, "ok": 2, "not_checked": 0},
        "completed": 4,
        "failed": 0,
        "unchecked": 0,
        "sources": 14,
        "domains": None,
    }
    first_line_zr = _render_body(body).splitlines()[0]
    assert " · 14 sources · 14 checks charged" in first_line_zr
    assert "domain" not in first_line_zr

    # Zero sources omits both sources and domains.
    body["stats"] = {
        "triage": {"fix": 2, "review": 0, "ok": 2, "not_checked": 0},
        "completed": 4,
        "failed": 0,
        "unchecked": 0,
        "sources": 0,
        "domains": 0,
    }
    first_line_zero = _render_body(body).splitlines()[0]
    assert "source" not in first_line_zero
    assert "domain" not in first_line_zero


def test_summary_line_uses_canonical_stats_without_deprecated_fields():
    body = {
        "review_id": "rev_stats_only",
        "view": "full",
        "status": "completed",
        "result": "issues_found",
        "stats": {
            "triage": {"fix": 2, "review": 1, "ok": 2, "not_checked": 0},
            "completed": 5,
            "failed": 1,
            "unchecked": 3,
            "sources": 8,
            "domains": 3,
        },
        "credits": {"charged": 5},
    }
    first_line = _render_body(body).splitlines()[0]
    assert (
        "5 completed, 2 issues, 1 closer look, 1 failed, 3 unchecked · 8 sources · 3 domains · 5 checks charged"
        in first_line
    )

    # Stats without triage still renders completed/failed/unchecked.
    no_triage_body = {
        "review_id": "rev_no_triage",
        "view": "full",
        "status": "completed",
        "result": "issues_found",
        "stats": {"completed": 3, "failed": 1, "unchecked": 2},
        "credits": {"charged": 3},
    }
    assert "3 completed, 1 failed, 2 unchecked · 3 checks charged" in _render_body(no_triage_body).splitlines()[0]

    # Empty stats still falls back to "no claims checked".
    empty_body = {
        "review_id": "rev_empty_stats",
        "view": "full",
        "status": "completed",
        "result": "unchecked",
        "stats": {"completed": 0, "failed": 0, "unchecked": 0, "sources": None, "domains": None},
        "credits": {"charged": 0},
    }
    assert "no claims checked" in _render_body(empty_body).splitlines()[0]


@pytest.mark.parametrize("issues_only", [False, True])
def test_render_review_prints_run_warnings_safely(issues_only):
    body = _load("review_completed.json")
    body["warnings"] = [
        {"code": "input_truncated", "verifier": None, "message": "Draft was truncated at 50,000 characters."},
        {
            "code": "citations_skipped",
            "verifier": "citation",
            "message": "Citations on [red]linked[/red] URLs are not checked.",
        },
        {"code": "silent_code", "verifier": None, "message": "   "},
    ]
    text = _render_body(body, issues_only=issues_only)
    assert "Warning: Draft was truncated at 50,000 characters." in text
    assert "Warning: citation: Citations on [red]linked[/red] URLs are not checked." in text
    assert "silent_code" not in text
    for line in text.splitlines():
        assert line == line.rstrip(), repr(line)


# ── --context ───────────────────────────────────────────────────────────────


def test_context_flag_is_trimmed_and_sent_for_text_draft(draft):
    clean = _load("review_completed.json")
    clean["outcome"] = "clean"
    clean["issues"] = []
    with respx.mock(base_url=BASE) as r:
        route_post = r.post("/review").respond(202, json=_load("review_accepted.json"))
        r.get("/reviews/442b6aa9").respond(200, json=clean)
        result = _invoke("review", draft, "--context", "  Preceding paragraph.  ", "--json")
    assert result.exit_code == 0, result.output
    body = json.loads(route_post.calls.last.request.content)
    assert body["context"] == "Preceding paragraph."


def test_context_is_omitted_when_flag_not_passed(draft):
    clean = _load("review_completed.json")
    clean["outcome"] = "clean"
    clean["issues"] = []
    with respx.mock(base_url=BASE) as r:
        route_post = r.post("/review").respond(202, json=_load("review_accepted.json"))
        r.get("/reviews/442b6aa9").respond(200, json=clean)
        result = _invoke("review", draft, "--json")
    assert result.exit_code == 0, result.output
    body = json.loads(route_post.calls.last.request.content)
    assert "context" not in body


def test_context_flag_rejected_for_file_upload(tmp_path):
    docx_file = tmp_path / "report.docx"
    docx_file.write_bytes(b"PK\x03\x04fake docx")
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        route_post = r.post("/review/file").respond(202, json=_load("review_accepted.json"))
        result = _invoke("review", str(docx_file), "--context", "Background")
    assert result.exit_code == 2
    assert "--context is not supported for file uploads" in result.output
    assert route_post.call_count == 0


def test_context_flag_with_stdin_draft():
    clean = _load("review_completed.json")
    clean["outcome"] = "clean"
    clean["issues"] = []
    with respx.mock(base_url=BASE) as r:
        route_post = r.post("/review").respond(202, json=_load("review_accepted.json"))
        r.get("/reviews/442b6aa9").respond(200, json=clean)
        result = runner.invoke(
            app,
            normalize_argv(["review", "-", "--context", "  Preceding stdin context.  ", "--json"]),
            input="She won in 2024.\n",
        )
    assert result.exit_code == 0, result.output
    body = json.loads(route_post.calls.last.request.content)
    assert body["text"] == "She won in 2024."
    assert body["context"] == "Preceding stdin context."


@pytest.mark.parametrize("url_draft", ["https://example.com/article", "HTTPS://example.com/article"])
def test_context_flag_rejected_for_url_draft(url_draft):
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        route_post = r.post("/review").respond(202, json=_load("review_accepted.json"))
        result = _invoke("review", url_draft, "--context", "Background")
    assert result.exit_code == 2
    assert "--context is not supported for URL drafts" in result.output
    assert route_post.call_count == 0


def test_context_flag_rejected_with_resume():
    result = _invoke("review", "--resume", "442b6aa9", "--context", "Background")
    assert result.exit_code == 2
    assert "Cannot combine --context with --resume" in result.output


@pytest.mark.parametrize("bad_context", ["   ", "x" * 1501])
def test_context_flag_invalid_value_exits_2_before_network(draft, bad_context):
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        route_post = r.post("/review").respond(202, json=_load("review_accepted.json"))
        result = _invoke("review", draft, "--context", bad_context)
    assert result.exit_code == 2
    assert route_post.call_count == 0


# ── --exclude-sources ────────────────────────────────────────────────────────


def test_exclude_sources_flag_repeatable_on_text_draft(draft):
    clean = _load("review_completed.json")
    clean["outcome"] = "clean"
    clean["issues"] = []
    with respx.mock(base_url=BASE) as r:
        route_post = r.post("/review").respond(202, json=_load("review_accepted.json"))
        r.get("/reviews/442b6aa9").respond(200, json=clean)
        result = _invoke(
            "review",
            draft,
            "--exclude-sources",
            "example.com",
            "--exclude-sources",
            "10.1000/xyz",
            "--json",
        )
    assert result.exit_code == 0, result.output
    body = json.loads(route_post.calls.last.request.content)
    assert body["exclude_sources"] == ["example.com", "10.1000/xyz"]


def test_exclude_sources_omitted_when_flag_not_passed(draft):
    clean = _load("review_completed.json")
    clean["outcome"] = "clean"
    clean["issues"] = []
    with respx.mock(base_url=BASE) as r:
        route_post = r.post("/review").respond(202, json=_load("review_accepted.json"))
        r.get("/reviews/442b6aa9").respond(200, json=clean)
        result = _invoke("review", draft, "--json")
    assert result.exit_code == 0, result.output
    body = json.loads(route_post.calls.last.request.content)
    assert "exclude_sources" not in body


def test_exclude_sources_flag_works_on_url_draft():
    clean = _load("review_completed.json")
    clean["outcome"] = "clean"
    clean["issues"] = []
    with respx.mock(base_url=BASE) as r:
        route_post = r.post("/review").respond(202, json=_load("review_accepted.json"))
        r.get("/reviews/442b6aa9").respond(200, json=clean)
        result = _invoke(
            "review",
            "https://example.com/article",
            "--exclude-sources",
            "mirror.example.com",
            "--json",
        )
    assert result.exit_code == 0, result.output
    body = json.loads(route_post.calls.last.request.content)
    assert body["exclude_sources"] == ["mirror.example.com"]


def test_exclude_sources_flag_works_on_file_upload(tmp_path):
    docx_file = tmp_path / "report.docx"
    docx_file.write_bytes(b"PK\x03\x04fake docx")
    clean = _load("review_completed.json")
    clean["outcome"] = "clean"
    clean["issues"] = []
    with respx.mock(base_url=BASE) as r:
        route_post = r.post("/review/file").respond(202, json=_load("review_accepted.json"))
        r.get("/reviews/442b6aa9").respond(200, json=clean)
        result = _invoke(
            "review",
            str(docx_file),
            "--exclude-sources",
            "example.com",
            "--exclude-sources",
            "https://blog.example.com/post",
            "--json",
        )
    assert result.exit_code == 0, result.output
    content = route_post.calls.last.request.content
    assert b'name="exclude_sources"' in content
    assert b'["example.com", "https://blog.example.com/post"]' in content


def test_exclude_sources_flag_rejected_with_resume():
    result = _invoke("review", "--resume", "442b6aa9", "--exclude-sources", "example.com")
    assert result.exit_code == 2
    assert "Cannot combine --exclude-sources with --resume" in result.output


def test_exclude_sources_flag_over_20_exits_2_before_network(draft):
    args = ["review", draft]
    for i in range(21):
        args.extend(["--exclude-sources", f"s{i}.example.com"])
    with respx.mock(base_url=BASE, assert_all_called=False) as r:
        route_post = r.post("/review").respond(202, json=_load("review_accepted.json"))
        result = _invoke(*args)
    assert result.exit_code == 2
    assert route_post.call_count == 0
