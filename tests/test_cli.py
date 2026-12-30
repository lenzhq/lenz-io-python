"""Canonical 2027-02-01 CLI test suite: key resolution, config, argv normalization,
``extract``, ``check``, ``usage``, ``login``/``logout``/``config``, ``help``,
error formatting, and removal of deprecated commands (``verify``/``assess``/``citecheck``).
"""

from __future__ import annotations

import io
import json
import re
import stat
from pathlib import Path
from typing import Any

import pytest
import respx
from rich.console import Console
from typer.testing import CliRunner

import lenz_io.cli as cli_pkg
from lenz_io import Lenz
from lenz_io.cli import _run, config as cfg, normalize_argv
from lenz_io.cli.app import app
from lenz_io.cli.errors import CLIError, to_payload
from lenz_io.cli.render import Output, render_check, render_extract, render_usage
from lenz_io.errors import (
    CheckFailed,
    CheckTimeout,
    LenzAuthError,
    LenzInvalidKeyError,
    LenzMissingKeyError,
    LenzQuotaExceededError,
    LenzRateLimitError,
    ReviewFailed,
    ReviewTimeout,
)
from lenz_io.models import (
    Check,
    ExtractedClaims,
    ExtractedStatement,
    Finding,
    Position,
    Usage,
    UsageCredits,
    UsageExtract,
)

runner = CliRunner()


class FakeClient:
    def __init__(
        self,
        *,
        extract_result: ExtractedClaims | None = None,
        check_result: Check | None = None,
        usage_result: Usage | None = None,
        raises: dict[str, Exception] | None = None,
    ) -> None:
        self._extract = extract_result
        self._check = check_result
        self._usage = usage_result
        self._raises = raises or {}
        self.extract_calls: list[dict[str, Any]] = []
        self.extract_file_calls: list[dict[str, Any]] = []
        self.check_calls: list[dict[str, Any]] = []

    def _maybe_raise(self, name: str) -> None:
        if name in self._raises:
            raise self._raises[name]

    def extract(
        self, *, text: str, language: str = "", focus: str = "", locate: bool | None = None, context: str | None = None
    ) -> Any:
        self._maybe_raise("extract")
        call: dict[str, Any] = {"text": text, "language": language, "focus": focus, "locate": locate}
        if context is not None:
            call["context"] = context
        self.extract_calls.append(call)
        return self._extract

    def extract_file(
        self,
        file: Any,
        *,
        filename: str | None = None,
        content_type: str | None = None,
        language: str = "",
        focus: str = "",
        locate: bool | None = None,
        start_page: int | None = None,
        end_page: int | None = None,
    ) -> Any:
        self._maybe_raise("extract_file")
        self.extract_file_calls.append(
            {
                "file": file,
                "filename": filename,
                "content_type": content_type,
                "language": language,
                "focus": focus,
                "locate": locate,
                "start_page": start_page,
                "end_page": end_page,
            }
        )
        return self._extract

    def check_and_wait(self, **kwargs: Any) -> Any:
        self._maybe_raise("check_and_wait")
        self.check_calls.append(kwargs)
        return self._check

    def usage(self) -> Any:
        self._maybe_raise("usage")
        return self._usage

    def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("LENZ_API_KEY", raising=False)
    monkeypatch.delenv("LENZ_BASE_URL", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(cfg, "config_path", lambda: tmp_path / "config.json")


def _patch_client(monkeypatch: pytest.MonkeyPatch, fake: FakeClient) -> FakeClient:
    monkeypatch.setattr(_run, "build_client", lambda **kw: fake)
    return fake


def _strip_ansi(s: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", s)


# ── config & argv ───────────────────────────────────────────────────────────


def test_key_precedence_perms_and_corrupt_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = cfg.save_api_key("file_key")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert cfg.resolve_api_key(None) == ("file_key", "file")
    monkeypatch.setenv("LENZ_API_KEY", "  env_key\n")
    assert cfg.resolve_api_key(None) == ("env_key", "env")
    assert cfg.resolve_api_key("  flag_key ") == ("flag_key", "flag")

    (tmp_path / "config.json").write_text("{not json", encoding="utf-8")
    monkeypatch.delenv("LENZ_API_KEY")
    with pytest.raises(cfg.ConfigError):
        cfg.resolve_api_key(None)
    res = runner.invoke(app, ["--json", "config"])
    assert res.exit_code == 0 and json.loads(res.stdout)["key_source"] == "none"
    res_logout = runner.invoke(app, ["logout"])
    assert res_logout.exit_code == 0 and not cfg.config_path().exists()


def test_login_logout_and_config_masking(monkeypatch: pytest.MonkeyPatch) -> None:
    res_login = runner.invoke(app, ["--api-key", "lenz_supersecretvalue", "login"])
    assert res_login.exit_code == 0
    res_cfg = runner.invoke(app, ["--json", "config"])
    payload = json.loads(res_cfg.stdout)
    assert payload["key_source"] == "file"
    assert "supersecret" not in payload["api_key"]

    monkeypatch.setenv("LENZ_API_KEY", "lenz_envstillset")
    res_out = runner.invoke(app, ["--json", "logout"])
    assert res_out.exit_code == 0
    assert json.loads(res_out.stdout)["env_key_present"] is True


def test_normalize_argv_and_main(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib
    import os
    import sys
    import types

    assert normalize_argv(["extract", "x", "--json"]) == ["--json", "extract", "x"]
    assert normalize_argv(["extract", "--", "--json"]) == ["extract", "--", "--json"]
    assert normalize_argv(["config", "--base-url", "https://s"]) == ["--base-url", "https://s", "config"]
    assert normalize_argv(["check", "--api-key", "--json", "stmt"]) == ["--json", "check", "--api-key", "stmt"]

    ran: dict[str, bool] = {}
    monkeypatch.setattr(
        importlib, "import_module", lambda name: types.SimpleNamespace(app=lambda: ran.setdefault("ok", True))
    )
    monkeypatch.setattr(sys, "argv", ["lenz", "extract", "x", "--no-color"])
    monkeypatch.setattr(cli_pkg, "force_utf8_streams", lambda: None)
    cli_pkg.main()
    assert ran["ok"] is True and os.environ.get("NO_COLOR") == "1"


def test_build_client_sets_cli_user_agent_and_api_version() -> None:
    from lenz_io.cli.client import build_client, cli_user_agent

    with build_client(api_key="lenz_k", base_url="") as c:
        assert c._client.headers["User-Agent"] == cli_user_agent()
        assert c._client.headers["X-Lenz-API-Version"] == "2027-02-01"
        assert c._owns_client is True


def test_help_and_removed_legacy_commands() -> None:
    assert runner.invoke(app, ["help"]).exit_code == 0
    res_rev = runner.invoke(app, ["help", "review"])
    assert res_rev.exit_code == 0 and "--resume" in _strip_ansi(res_rev.output)
    assert runner.invoke(app, ["help", "nope"]).exit_code == 2

    for removed in ("verify", "assess", "citecheck", "status", "show"):
        res = runner.invoke(app, [removed])
        assert res.exit_code == 2, removed


def test_read_text_arg_tty_and_pipe(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Tty:
        def isatty(self) -> bool:
            return True

        def read(self) -> str:
            raise AssertionError("must not read tty")

    monkeypatch.setattr("sys.stdin", _Tty())
    with pytest.raises(CLIError) as exc:
        _run.read_text_arg(None)
    assert exc.value.code == "no_input" and exc.value.exit_code == 2

    class _Pipe(io.StringIO):
        def isatty(self) -> bool:
            return False

    monkeypatch.setattr("sys.stdin", _Pipe("piped statement"))
    assert _run.read_text_arg(None) == "piped statement"


@pytest.mark.parametrize("cmd", [["extract", "x"], ["check", "x"], ["usage"]])
def test_no_key_is_friendly_json(monkeypatch: pytest.MonkeyPatch, cmd: list[str]) -> None:
    _patch_client(monkeypatch, FakeClient())
    res = runner.invoke(app, ["--json", *cmd])
    assert res.exit_code == 1
    payload = json.loads(res.stdout)
    assert payload["error"]["code"] == "no_api_key"
    assert "lenz login" in payload["error"]["fix"]


# ── extract ─────────────────────────────────────────────────────────────────


def test_extract_cli_text_file_and_flags(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LENZ_API_KEY", "lenz_k")
    fake = _patch_client(
        monkeypatch,
        FakeClient(
            extract_result=ExtractedClaims(
                status="ready",
                statements=[
                    ExtractedStatement(
                        statement="Earth is round.", positions=[Position(start=0, end=15, text="Earth is round.")]
                    )
                ],
                language="en",
            )
        ),
    )

    res = runner.invoke(
        app,
        [
            "--json",
            "extract",
            "Earth is round.",
            "--focus",
            "astronomy",
            "--language",
            "AUTO",
            "--locate",
            "--context",
            "ctx",
        ],
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["statements"][0]["statement"] == "Earth is round."
    assert fake.extract_calls[-1] == {
        "text": "Earth is round.",
        "language": "auto",
        "focus": "astronomy",
        "locate": True,
        "context": "ctx",
    }

    pdf = tmp_path / "report.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    res_pdf = runner.invoke(app, ["--json", "extract", str(pdf), "--start-page", "2", "--end-page", "5"])
    assert res_pdf.exit_code == 0, res_pdf.output
    assert fake.extract_file_calls[-1]["start_page"] == 2 and fake.extract_file_calls[-1]["end_page"] == 5

    res_bad_ctx = runner.invoke(app, ["--json", "extract", str(pdf), "--context", "bg"])
    assert res_bad_ctx.exit_code == 2

    res_url_ctx = runner.invoke(app, ["--json", "extract", "https://example.com/a", "--context", "bg"])
    assert res_url_ctx.exit_code == 2

    empty_doc = tmp_path / "empty.docx"
    empty_doc.write_bytes(b"")
    assert runner.invoke(app, ["extract", str(empty_doc)]).exit_code == 2


def test_render_extract_check_and_usage_pretty() -> None:
    def _capture(fn: Any, *args: Any) -> str:
        buf = io.StringIO()
        out = Output(json_mode=False, no_color=True)
        out.json_mode = False
        out.console = Console(file=buf, no_color=True, width=200)
        fn(out, *args)
        return buf.getvalue()

    ext = ExtractedClaims(
        status="ready",
        statements=[
            ExtractedStatement(
                statement="A rose 5% [sic] at [/docs].",
                positions=[Position(start=0, end=27, text="A rose 5% [sic] at [/docs].")],
            )
        ],
        language="de",
    )
    txt_ext = _capture(render_extract, ext)
    assert "Language: de" in txt_ext and 'at 0-27: "A rose 5% [sic] at [/docs]."' in txt_ext
    assert "A rose 5% [sic] at [/docs]." in txt_ext

    ext_multi = ExtractedClaims(
        status="ready",
        statements=[
            ExtractedStatement(statement="First [sic] claim."),
            ExtractedStatement(statement="Second [/docs] claim."),
        ],
    )
    txt_ext_multi = _capture(render_extract, ext_multi)
    assert "First [sic] claim." in txt_ext_multi
    assert "Second [/docs] claim." in txt_ext_multi

    assert "No statements matched" in _capture(render_extract, ExtractedClaims(status="no_match", statements=[]))
    assert "No checkable statement" in _capture(
        render_extract, ExtractedClaims(status="no_checkable_claim", statements=[])
    )

    chk = Check(
        check_id="chk_1",
        verifier="fact",
        status="completed",
        result="issues_found",
        findings=[
            Finding(
                index=0,
                verifier="fact",
                status="completed",
                triage="review",
                statement="Unverifiable claim.",
                verdict="Insufficient evidence",
                confidence="medium",
                rationale="No public record found.",
            ),
            Finding(
                index=1,
                verifier="fact",
                status="completed",
                triage="fix",
                statement="Wrong claim.",
                verdict="Contradicted",
                confidence="high",
                rationale="Contradicted by primary record.",
            ),
        ],
    )
    txt_chk = _capture(render_check, chk)
    assert "Insufficient evidence" in txt_chk
    assert "Contradicted" in txt_chk
    assert "/10" not in txt_chk

    usage = Usage(
        plan="pro",
        plan_label="Pro",
        credits=UsageCredits(total=5000, used=100, remaining=4900, extra=200, resets_at="2027-03-01T00:00:00Z"),
        costs={"review": 1, "check": 1, "extract": 1},
        extract=UsageExtract(calls_today=3, daily_limit=1000, unlimited=False),
    )
    txt_u = _capture(render_usage, usage)
    assert "Pro" in txt_u and "4900" in txt_u


def test_cli_sdk_error_exit_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LENZ_API_KEY", "lenz_k")
    for err, expected_code, expected_error_code in (
        (LenzAuthError(message="bad key", status_code=401), 1, "unauthorized"),
        (LenzInvalidKeyError(message="invalid key", status_code=401), 1, "unauthorized"),
        (LenzMissingKeyError(message="missing key"), 1, "unauthorized"),
        (LenzQuotaExceededError(message="out", status_code=402, code="no_credits"), 1, "no_credits"),
        (LenzRateLimitError(message="slow", status_code=429, retry_after=10), 1, "rate_limited"),
        (CheckTimeout(message="check timed out", check_id="chk_1"), 1, "timeout"),
        (ReviewTimeout(message="review timed out", review_id="rev_1"), 1, "timeout"),
        (CheckFailed(message="check failed", check_id="chk_1"), 1, "pipeline_failed"),
        (ReviewFailed(message="review failed", review_id="rev_1"), 1, "pipeline_failed"),
    ):
        assert to_payload(err)["error"]["code"] == expected_error_code
        _patch_client(monkeypatch, FakeClient(raises={"usage": err}))
        res = runner.invoke(app, ["--json", "usage"])
        assert res.exit_code == expected_code
        assert json.loads(res.stdout)["error"]["code"] == expected_error_code


def test_extract_context_trims_over_wire(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LENZ_API_KEY", "lenz_test_key")
    monkeypatch.setattr(_run, "build_client", lambda **kw: Lenz(api_key="lenz_test_key"))
    with respx.mock(base_url="https://lenz.io/api/v1") as r:
        route = r.post("/extract").respond(200, json={"status": "ready", "statements": [{"statement": "Ada won."}]})
        res = runner.invoke(app, ["--json", "extract", "She won.", "--context", "  About Ada.  "])
    assert res.exit_code == 0, res.output
    assert json.loads(route.calls.last.request.content)["context"] == "About Ada."
