"""Deprecated-API cleanup tests for the `lenz` CLI, README, and examples.

Verifies:
1. Stripped-deprecated payloads (no `outcome`, `summary`, `claims`, `is_issue`,
   `more_claims`, `more_citations`, `stats.checked`, `stats.issues`) work end-to-end
   through `lenz review`, `render_review`, `render_progress`, `render_extract`,
   and `render_check`.
2. All five canonical `result` values map to the expected exit codes (`0` ONLY
   for `clean`, `1` for `needs_review` and `issues_found`, `2` for `incomplete`
   and `unchecked`).
3. Legacy CLI subcommands (`assess`, `verify`, `citecheck`) emit a concise
   deprecation notice to `stderr` while keeping `--json` `stdout` completely clean.
4. AST ratchets ensure only `commands.py`, `verify.py`, and `citecheck.py` call
   deprecated SDK methods, and `review.py` / canonical `render.py` functions
   have zero deprecated endpoint or property usage.
5. Canonical `README.md` code blocks and canonical `examples/core/` scripts do
   not use deprecated fields (`outcome`, `is_issue`, `summary`, `max_citations`).
"""

from __future__ import annotations

import ast
import io
import json
import re
from pathlib import Path

import pytest
import respx
from rich.console import Console
from typer.testing import CliRunner

from lenz_io import Check, ExtractedClaims, Lenz, ReviewFull
from lenz_io.cli import _run, config as cfg, normalize_argv
from lenz_io.cli.app import app
from lenz_io.cli.render import Output, render_check, render_extract
from lenz_io.cli.review import exit_code_for_review, render_progress, render_review

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_DIR = REPO_ROOT / "src" / "lenz_io" / "cli"
BASE = "https://lenz.io/api/v1"
runner = CliRunner()


@pytest.fixture()
def isolated_cli(monkeypatch, tmp_path):
    monkeypatch.delenv("LENZ_BASE_URL", raising=False)
    monkeypatch.setenv("LENZ_API_KEY", "lenz_test_key")
    monkeypatch.setattr(cfg, "config_path", lambda: tmp_path / "config.json")
    monkeypatch.setattr("lenz_io.client.time.sleep", lambda s: None)
    monkeypatch.setattr(_run, "build_client", lambda **kw: Lenz(api_key="lenz_test_key"))
    return tmp_path


def _stripped_review_payload(result_value: str = "issues_found") -> dict:
    """Canonical review payload with every deprecated field omitted."""
    return {
        "review_id": "rev_clean_01",
        "view": "full",
        "status": "completed",
        "result": result_value,
        "policy": {"max_checks": 25},
        "stats": {
            "triage": {"fix": 1, "review": 1, "ok": 1, "not_checked": 0},
            "completed": 3,
            "failed": 0,
            "unchecked": 1,
            "sources": 6,
            "domains": 3,
        },
        "credits": {"charged": 3},
        "warnings": [{"code": "input_truncated", "verifier": None, "message": "Trimmed trailing appendix."}],
        "findings": [
            {
                "index": 0,
                "verifier": "fact",
                "status": "completed",
                "triage": "fix",
                "statement": "The treaty entered into force in 2020.",
                "positions": [{"start": 0, "end": 38, "text": "The treaty entered into force in 2020."}],
                "verdict": "Inaccurate",
                "confidence": "high",
                "rationale": "The treaty entered into force on 1 January 2021.",
                "suggestion": {"rewrite": "The treaty entered into force on 1 January 2021."},
                "fact": {"url": "https://lenz.io/workbench/rev_clean_01"},
            },
            {
                "index": 1,
                "verifier": "fact",
                "status": "completed",
                "triage": "review",
                "statement": "Adoption grew quickly in 2024.",
                "verdict": "Mixed",
                "confidence": "low",
                "rationale": "Surveys disagree on adoption rates.",
            },
            {
                "index": 2,
                "verifier": "citation",
                "status": "completed",
                "triage": "ok",
                "statement": "GDP rose 2% according to the report.",
                "verdict": "Supported",
                "citation": {"cited": {"url": "https://example.org/report"}},
            },
        ],
        "unchecked": [
            {"verifier": "fact", "index": 3, "statement": "An extra statement past budget."},
        ],
    }


def _render_to_str(fn, *args, **kwargs) -> str:
    buf = io.StringIO()
    out = Output(json_mode=False, no_color=True)
    out.json_mode = False
    out.console = Console(file=buf, no_color=True, width=200, highlight=False)
    fn(out, *args, **kwargs)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("result_value", "expected_exit"),
    [
        ("clean", 0),
        ("needs_review", 1),
        ("issues_found", 1),
        ("incomplete", 2),
        ("unchecked", 2),
    ],
)
def test_stripped_deprecated_review_exit_codes_all_five_results(isolated_cli, result_value: str, expected_exit: int):
    draft = isolated_cli / "draft.md"
    draft.write_text("The treaty entered into force in 2020.\n", encoding="utf-8")
    payload = _stripped_review_payload(result_value)

    # Direct helper check (no `outcome` field present).
    model = ReviewFull.model_validate(payload)
    assert model.outcome is None
    assert exit_code_for_review(model) == expected_exit

    # End-to-end CLI check (verifies `_is_full_review_body` accepts stripped canonical payload).
    with respx.mock(base_url=BASE) as r:
        r.post("/review").respond(202, json={"review_id": "rev_clean_01", "status": "queued"})
        r.get("/reviews/rev_clean_01").respond(200, json=payload)
        res = runner.invoke(app, normalize_argv(["review", str(draft), "--json"]))
    assert res.exit_code == expected_exit, res.output
    parsed = json.loads(res.stdout)
    assert parsed["review_id"] == "rev_clean_01"
    assert parsed["result"] == result_value


def test_stripped_deprecated_render_review_and_progress():
    payload = _stripped_review_payload("issues_found")
    model = ReviewFull.model_validate(payload)

    full_text = _render_to_str(render_review, model, issues_only=False)
    assert "Review rev_clean_01: issues found" in full_text
    assert "3 completed, 1 issue, 1 closer look, 1 unchecked" in full_text
    assert "6 sources · 3 domains · 3 checks charged" in full_text
    assert "Warning: Trimmed trailing appendix." in full_text
    assert "[1/3] The treaty entered into force in 2020. · at 0-38" in full_text
    assert "Inaccurate (high) · fact check" in full_text
    assert "Suggested rewrite: The treaty entered into force on 1 January 2021." in full_text
    assert "1 more statement was found but not checked. (limit: 25)" in full_text

    issues_text = _render_to_str(render_review, model, issues_only=True)
    assert "The treaty entered into force in 2020." in issues_text
    assert "No issues." not in issues_text
    assert "Needs review" in issues_text
    assert "Adoption grew quickly in 2024." in issues_text
    assert "GDP rose 2%" not in issues_text

    in_flight = ReviewFull.model_validate(
        {
            **payload,
            "status": "verifying",
            "result": None,
            "progress": {"message": "Checking statements…", "completed": 2, "total": 3},
        }
    )
    buf = io.StringIO()
    Console(file=buf, no_color=True, width=200).print(render_progress(in_flight))
    prog = buf.getvalue()
    assert "Checking statements… (2/3)" in prog
    assert "[1/3]" in prog


def test_stripped_deprecated_render_extract_and_check():
    extracted = ExtractedClaims.model_validate(
        {
            "status": "ready",
            "language": "en",
            "statements": [
                {
                    "statement": "Water boils at 100 C.",
                    "positions": [{"start": 0, "end": 21, "text": "Water boils at 100 C."}],
                }
            ],
        }
    )
    ext_text = _render_to_str(render_extract, extracted)
    assert "Claim: Water boils at 100 C." in ext_text
    assert 'at 0-21: "Water boils at 100 C."' in ext_text

    checked = Check.model_validate(
        {
            "check_id": "chk_1",
            "verifier": "fact",
            "status": "completed",
            "result": "issues_found",
            "stats": {
                "triage": {"fix": 1, "review": 0, "ok": 0, "not_checked": 0},
                "completed": 1,
                "failed": 0,
                "unchecked": 0,
                "sources": 4,
                "domains": 2,
            },
            "findings": [
                {
                    "index": 0,
                    "verifier": "fact",
                    "status": "completed",
                    "triage": "fix",
                    "statement": "The Earth is flat.",
                    "verdict": "Inaccurate",
                    "confidence": "high",
                    "rationale": "The Earth is an oblate spheroid.",
                }
            ],
        }
    )
    chk_text = _render_to_str(render_check, checked)
    assert "Inaccurate (high) — The Earth is flat." in chk_text
    assert "4 sources · 2 domains" in chk_text


def test_legacy_cli_subcommands_emit_stderr_deprecation_notice_and_keep_json_stdout_clean(isolated_cli):
    draft = isolated_cli / "draft.md"
    draft.write_text("Water boils at 100 C according to [wiki](https://example.org).\n", encoding="utf-8")

    # 1. assess --json
    with respx.mock(base_url=BASE) as r:
        r.post("/assess").respond(
            200,
            json={
                "claims": [
                    {
                        "claim": "Water boils at 100 C.",
                        "status": "completed",
                        "verdict": "True",
                        "confidence": "high",
                        "rationale": "At sea level.",
                    }
                ]
            },
        )
        res_assess = runner.invoke(app, normalize_argv(["assess", "Water boils at 100 C.", "--json"]))
    assert res_assess.exit_code == 0, res_assess.output
    assert json.loads(res_assess.stdout)["claims"][0]["verdict"] == "True"
    assert "deprecated" in res_assess.stderr.lower()
    assert "lenz check" in res_assess.stderr

    # 2. verify --detach --json
    with respx.mock(base_url=BASE) as r:
        r.post("/verify").respond(202, json={"task_id": "t_123", "status": "queued"})
        res_verify = runner.invoke(app, normalize_argv(["verify", "Water boils at 100 C.", "--detach", "--json"]))
    assert res_verify.exit_code == 0, res_verify.output
    assert json.loads(res_verify.stdout) == {"status": "submitted", "task_id": "t_123"}
    assert "deprecated" in res_verify.stderr.lower()
    assert "lenz check" in res_verify.stderr

    # 3. citecheck --detach --json
    with respx.mock(base_url=BASE) as r:
        r.post("/citecheck").respond(202, json={"citecheck_id": "cc_123", "status": "queued"})
        res_cite = runner.invoke(app, normalize_argv(["citecheck", str(draft), "--detach", "--json"]))
    assert res_cite.exit_code == 0, res_cite.output
    assert json.loads(res_cite.stdout) == {"status": "submitted", "citecheck_id": "cc_123"}
    assert "deprecated" in res_cite.stderr.lower()
    assert "lenz check" in res_cite.stderr


def test_review_issues_preserves_unchecked_citations_and_citation_reasons():
    # 1. Review containing only a not_checked citation lists it under "Check these by hand" in --issues.
    unchecked_only = ReviewFull.model_validate(
        {
            "review_id": "rev_unc",
            "status": "completed",
            "result": "clean",
            "credits": {"charged": 0},
            "findings": [
                {
                    "index": 0,
                    "verifier": "citation",
                    "status": "completed",
                    "triage": "not_checked",
                    "statement": "A paywalled citation.",
                    "verdict": "Not checked",
                    "citation": {
                        "cited": {"url": "https://example.org/paywall"},
                        "reason": "login_required",
                        "hint": "Page asks for [bold]login[/bold].",
                    },
                }
            ],
        }
    )
    text_unc = _render_to_str(render_review, unchecked_only, issues_only=True)
    assert "Check these by hand" in text_unc
    assert "Page asks for [bold]login[/bold]." in text_unc
    assert "https://example.org/paywall" in text_unc
    assert "No issues." not in text_unc

    # 2. Unsupported citation findings without rationale still print actionable reason (DOI / page not found),
    #    failed citation findings print their link, and Rich markup in statement/rationale is escaped.
    cit_reasons = ReviewFull.model_validate(
        {
            "review_id": "rev_cit",
            "status": "completed",
            "result": "issues_found",
            "credits": {"charged": 2},
            "findings": [
                {
                    "index": 0,
                    "verifier": "citation",
                    "status": "completed",
                    "triage": "fix",
                    "statement": "Claim with [red]bad[/red] DOI.",
                    "verdict": "Unsupported",
                    "citation": {"cited": {"doi": "10.9999/missing"}, "reason": "doi_not_found"},
                },
                {
                    "index": 1,
                    "verifier": "citation",
                    "status": "completed",
                    "triage": "fix",
                    "statement": "Claim with dead link.",
                    "verdict": "Unsupported",
                    "citation": {"cited": {"url": "https://example.org/404"}, "reason": "page_not_found"},
                },
                {
                    "index": 2,
                    "verifier": "citation",
                    "status": "failed",
                    "statement": "Timed-out citation.",
                    "citation": {"cited": {"url": "https://example.org/slow"}},
                    "failure": {"code": "timeout", "hint": "Fetch timed out."},
                },
            ],
        }
    )
    text_cit = _render_to_str(render_review, cit_reasons, issues_only=True)
    assert "Claim with [red]bad[/red] DOI." in text_cit
    assert "DOI not registered." in text_cit
    assert "Page not found." in text_cit
    assert "https://example.org/slow" in text_cit


def test_review_issues_falls_back_to_flagged_when_triage_omitted():
    # Pre-triage findings body (triage=None, is_issue=True) still surfaces in --issues and summary.
    pre_triage = ReviewFull.model_validate(
        {
            "review_id": "rev_pre_triage",
            "status": "completed",
            "result": "issues_found",
            "credits": {"charged": 1},
            "findings": [
                {
                    "index": 0,
                    "verifier": "fact",
                    "status": "completed",
                    "is_issue": True,
                    "statement": "Legacy finding without triage.",
                    "verdict": "Inaccurate",
                    "confidence": "high",
                    "rationale": "Wrong [bold]date[/bold].",
                }
            ],
        }
    )
    text = _render_to_str(render_review, pre_triage, issues_only=True)
    assert "1 completed, 1 issue" in text.splitlines()[0]
    assert "Legacy finding without triage." in text
    assert "Wrong [bold]date[/bold]." in text
    assert "No issues." not in text


def test_is_full_review_body_accepts_canonical_and_rejects_malformed():
    from lenz_io._core import _is_full_review_body

    assert _is_full_review_body({"review_id": "r1", "status": "completed", "findings": []}, "r1") is True
    assert _is_full_review_body({"review_id": "r1", "status": "completed", "findings": []}, "r2") is False
    assert _is_full_review_body({"review_id": "r1", "findings": []}, "r1") is False
    assert _is_full_review_body({"review_id": "r1", "status": "completed"}, "r1") is False
    assert _is_full_review_body("not a dict", "r1") is False


# ── AST Ratchets: CLI deprecated endpoints & properties ─────────────────────

_DEPRECATED_SDK_METHODS = frozenset(
    {
        "assess",
        "verify",
        "verify_and_wait",
        "verify_batch",
        "select_claims",
        "get_status",
        "verifications",
        "citecheck",
        "citecheck_and_wait",
        "get_citecheck",
        "_wait_citecheck",
    }
)
_LEGACY_CLI_FILES = frozenset({"commands.py", "verify.py", "citecheck.py"})

_DEPRECATED_REVIEW_ATTRS = frozenset(
    {
        "outcome",
        "summary",
        "claims",
        "is_issue",
        "max_citations",
        "more_claims",
        "more_citations",
        "issues",
        "failures",
        "citations",
        "citation_issues",
        "citation_failures",
        "checked",
    }
)

_CANONICAL_RENDER_FUNCS = frozenset(
    {
        "render_extract",
        "_render_positions",
        "render_check",
        "render_run_warnings",
        "render_usage",
    }
)


def _attr_names_in_node(node: ast.AST) -> list[tuple[int, str]]:
    return [(n.lineno, n.attr) for n in ast.walk(node) if isinstance(n, ast.Attribute)]


def _client_method_calls(tree: ast.AST) -> list[tuple[int, str]]:
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in _DEPRECATED_SDK_METHODS:
                hits.append((node.lineno, node.func.attr))
        elif isinstance(node, ast.Attribute) and node.attr == "verifications":
            hits.append((node.lineno, node.attr))
    return hits


def test_cli_ratchet_only_legacy_modules_call_deprecated_sdk_methods():
    violations: list[str] = []
    for path in sorted(CLI_DIR.glob("*.py")):
        if path.name in _LEGACY_CLI_FILES:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for lineno, method in _client_method_calls(tree):
            violations.append(f"{path.name}:{lineno} calls client.{method}")
    assert not violations, "Non-legacy CLI modules must not call deprecated SDK methods:\n" + "\n".join(violations)


def test_cli_ratchet_review_and_canonical_render_use_zero_deprecated_properties():
    review_path = CLI_DIR / "review.py"
    review_tree = ast.parse(review_path.read_text(encoding="utf-8"), filename=str(review_path))
    review_violations = [
        f"review.py:{lineno} accesses .{attr}"
        for lineno, attr in _attr_names_in_node(review_tree)
        if attr in _DEPRECATED_REVIEW_ATTRS
    ]
    assert not review_violations, "review.py must not access deprecated properties:\n" + "\n".join(review_violations)

    render_path = CLI_DIR / "render.py"
    render_tree = ast.parse(render_path.read_text(encoding="utf-8"), filename=str(render_path))
    render_violations: list[str] = []
    for node in render_tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in _CANONICAL_RENDER_FUNCS:
            for lineno, attr in _attr_names_in_node(node):
                if attr in _DEPRECATED_REVIEW_ATTRS:
                    render_violations.append(f"render.py:{lineno} ({node.name}) accesses .{attr}")
    assert not render_violations, "Canonical render.py functions must not access deprecated properties:\n" + "\n".join(
        render_violations
    )


# ── Ratchet: README canonical quickstart blocks & canonical examples/ ────────

_DEPRECATED_DOC_PATTERNS = (
    re.compile(r"\.outcome\b"),
    re.compile(r"\.is_issue\b"),
    re.compile(r"\.summary\b"),
    re.compile(r"\bmax_citations\s*="),
)

_CANONICAL_EXAMPLES = (
    "examples/core/quickstart.py",
    "examples/core/review_draft.py",
    "examples/core/check_statements.py",
    "examples/core/verify_llm_output.py",
    "examples/core/fastapi_async.py",
    "examples/core/fastapi_webhook.py",
)


def test_canonical_examples_use_zero_deprecated_fields():
    violations: list[str] = []
    for rel in _CANONICAL_EXAMPLES:
        path = REPO_ROOT / rel
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            for pat in _DEPRECATED_DOC_PATTERNS:
                if pat.search(line):
                    violations.append(f"{rel}:{lineno}: {line.strip()}")
    assert not violations, "Canonical examples must not use deprecated fields:\n" + "\n".join(violations)


def test_readme_canonical_python_blocks_use_zero_deprecated_fields():
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    # Check python fenced blocks in the canonical sections (before legacy/migration appendix).
    # Blocks that explicitly demonstrate legacy `assess`, `verify`, `citecheck`, or `out.raw` are excluded.
    legacy_markers = ("client.assess(", "client.verify", "client.citecheck", "out.raw")
    violations: list[str] = []
    in_py = False
    block_start = 0
    block_lines: list[tuple[int, str]] = []
    for lineno, line in enumerate(readme.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("```python"):
            in_py = True
            block_start = lineno
            block_lines = []
            continue
        if in_py and stripped.startswith("```"):
            in_py = False
            block_text = "\n".join(text for _, text in block_lines)
            if not any(m in block_text for m in legacy_markers):
                for ln, text in block_lines:
                    for pat in _DEPRECATED_DOC_PATTERNS:
                        if pat.search(text):
                            violations.append(f"README.md:{ln} (block@{block_start}): {text.strip()}")
            continue
        if in_py:
            block_lines.append((lineno, line))
    assert not violations, "Canonical README.md python blocks must not use deprecated fields:\n" + "\n".join(violations)
