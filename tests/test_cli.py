"""CLI test suite — mocks at the SDK boundary (a FakeClient), so no test hits
the network. Covers the plan's matrix: key resolution + precedence, config
perms, the no-key path, the ``--json`` success/error contract, the corrected
status codes, the ``verify`` lifecycle (poll → needs_input → select → verdict),
Ctrl-C resume handle, ``--resume`` expiry fallback, and the lazy-import guard.
"""

from __future__ import annotations

import json
import re
import stat
from urllib.parse import urlparse

import pytest
from typer.testing import CliRunner

import lenz_io.cli
import lenz_io.cli as cli_pkg
from lenz_io.cli import _run, config as cfg, normalize_argv, verify as verify_mod
from lenz_io.cli.app import app
from lenz_io.cli.errors import CLIError
from lenz_io.errors import (
    LenzAuthError,
    LenzQuotaExceededError,
    LenzRateLimitError,
)
from lenz_io.models import (
    AssessClaim,
    Assessment,
    AssessResponse,
    Audit,
    BatchAccepted,
    CandidateClaim,
    DebateSide,
    ExtractedClaims,
    Source,
    TaskAccepted,
    TaskStatus,
    Usage,
    UsageCapacity,
    UsageCredits,
    UsageExtract,
    Verification,
)

runner = CliRunner()


# ── fakes ───────────────────────────────────────────────────────────────────
class _FakeVerifications:
    def __init__(self, mapping=None, error=None):
        self._mapping = mapping or {}
        self._error = error

    def get(self, vid):
        if self._error:
            raise self._error
        return self._mapping[vid]


class FakeClient:
    """Scriptable stand-in for ``lenz_io.Lenz`` used by the CLI."""

    def __init__(
        self,
        *,
        extract_result=None,
        assess_result=None,
        verify_task=None,
        statuses=None,
        select_task=None,
        verifications=None,
        usage_result=None,
        raises=None,
    ):
        self._extract = extract_result
        self._assess = assess_result
        self._verify_task = verify_task or TaskAccepted(task_id="t-1", status="queued")
        self._statuses = list(statuses or [])
        # None → select() builds one task per selected text (realistic batch
        # fan-out); pass select_task to override with a fixed BatchAccepted.
        self._select_task = select_task
        self.verifications = verifications or _FakeVerifications()
        self._usage = usage_result
        self._raises = raises or {}
        self.extract_calls: list = []
        self.extract_file_calls: list = []
        self.assess_calls: list = []
        self.verify_calls: list = []
        self.select_calls: list = []
        self.status_calls: list = []

    def _maybe_raise(self, name):
        if name in self._raises:
            raise self._raises[name]

    def extract(self, *, text, language="", focus="", locate=None, context=None):
        self._maybe_raise("extract")
        call = {"text": text, "language": language, "focus": focus, "locate": locate}
        if context is not None:
            call["context"] = context
        self.extract_calls.append(call)
        return self._extract

    def extract_file(
        self,
        file,
        *,
        filename=None,
        content_type=None,
        language="",
        focus="",
        locate=None,
        start_page=None,
        end_page=None,
    ):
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

    def assess(self, claim="", *, text="", claims=None, language="", timeout=None):
        # Same signature as the real client: one claim (`claim`, `text` alias)
        # or a list (`claims`), never both.
        self._maybe_raise("assess")
        if claims is not None and (claim or text):
            raise ValueError("assess takes either one claim (claim=) or a list (claims=), not both")
        self.assess_calls.append({"claim": claim or text, "claims": claims, "language": language, "timeout": timeout})
        return self._assess

    def verify(self, claim, **kwargs):
        self.verify_calls.append((claim, kwargs))
        return self._verify_task

    def get_status(self, task_id):
        self.status_calls.append(task_id)
        self._maybe_raise("get_status")
        return self._statuses.pop(0)

    def select(self, task_id, *, claims=None, texts=None):
        # Same signature as the real client (2.10.0): `claims` is the name,
        # `texts` the alias. The CLI calls `claims=`.
        chosen = claims or texts
        self.select_calls.append((task_id, chosen))
        if self._select_task is not None:
            return self._select_task
        return BatchAccepted(
            batch_id="b-1",
            items=[TaskAccepted(task_id=f"sel-{i + 1}", claim_text=t) for i, t in enumerate(chosen)],
        )

    def usage(self):
        self._maybe_raise("usage")
        return self._usage

    def close(self):
        pass


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    """No ambient key/env, config in a temp dir, instant polling."""
    monkeypatch.delenv("LENZ_API_KEY", raising=False)
    monkeypatch.delenv("LENZ_BASE_URL", raising=False)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(cfg, "config_path", lambda: tmp_path / "config.json")
    monkeypatch.setattr(verify_mod, "POLL_INTERVAL", 0)


def _patch_client(monkeypatch, fake):
    monkeypatch.setattr(_run, "build_client", lambda **kw: fake)
    return fake


# ── key resolution + config ─────────────────────────────────────────────────
def test_key_precedence_flag_over_env_over_file(monkeypatch, tmp_path):
    cfg.save_api_key("file_key")
    assert cfg.resolve_api_key(None) == ("file_key", "file")
    monkeypatch.setenv("LENZ_API_KEY", "env_key")
    assert cfg.resolve_api_key(None) == ("env_key", "env")
    assert cfg.resolve_api_key("flag_key") == ("flag_key", "flag")


def test_resolve_strips_whitespace_from_key(monkeypatch, tmp_path):
    """A pasted key with a trailing newline must not survive to the wire (it's an
    illegal header value → cryptic 400). Strip at every source."""
    monkeypatch.setenv("LENZ_API_KEY", "  lenz_padded\n")
    assert cfg.resolve_api_key(None) == ("lenz_padded", "env")
    monkeypatch.delenv("LENZ_API_KEY")
    cfg.save_api_key("lenz_filekey")
    # simulate a polluted on-disk value
    (tmp_path / "config.json").write_text(json.dumps({"api_key": "lenz_filekey\n "}))
    assert cfg.resolve_api_key(None) == ("lenz_filekey", "file")
    assert cfg.resolve_api_key("  flagkey ") == ("flagkey", "flag")


def test_save_api_key_perms_0600(tmp_path):
    path = cfg.save_api_key("secret")
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode == 0o600
    assert json.loads(path.read_text())["api_key"] == "secret"


def test_corrupt_config_is_friendly(monkeypatch, tmp_path):
    (tmp_path / "config.json").write_text("{not json")
    with pytest.raises(cfg.ConfigError):
        cfg.resolve_api_key(None)


# ── global options accepted in any position (argv normalization) ─────────────
def test_normalize_argv_hoists_json_after_command():
    assert normalize_argv(["extract", "x", "--json"]) == ["--json", "extract", "x"]


def test_normalize_argv_before_command_unchanged():
    assert normalize_argv(["--json", "extract", "x"]) == ["--json", "extract", "x"]


def test_normalize_argv_value_option_carries_value():
    assert normalize_argv(["config", "--base-url", "https://s"]) == ["--base-url", "https://s", "config"]
    assert normalize_argv(["config", "--base-url=https://s"]) == ["--base-url=https://s", "config"]


def test_normalize_argv_respects_double_dash():
    # text that literally looks like a flag, after `--`, is left in place
    assert normalize_argv(["extract", "--", "--json"]) == ["extract", "--", "--json"]


def test_build_client_overrides_only_user_agent():
    """The CLI sets a distinct UA via the SDK's user_agent= param while the SDK
    keeps ownership of its other default headers (so a new one can't be dropped),
    and owns/closes the client (no injected-client leak)."""
    from lenz_io.cli.client import build_client, cli_user_agent

    c = build_client(api_key="k", base_url="")
    assert c._client.headers["User-Agent"] == cli_user_agent()
    assert c._client.headers["X-Lenz-API-Version"]  # SDK default preserved, not hand-copied
    assert c._owns_client is True  # close() will actually close it
    c.close()


def test_normalize_argv_value_opt_does_not_swallow_a_flag():
    # `--api-key` with a flag-looking next token must NOT consume it as its value
    # (that silently loses the --json flag + makes the key the string "--json").
    # Leave --api-key in place so Click reports a clear error; --json still hoists.
    assert normalize_argv(["verify", "--api-key", "--json", "claim"]) == [
        "--json",
        "verify",
        "--api-key",
        "claim",
    ]


def test_normalize_argv_trailing_value_opt_with_no_value():
    # `--api-key` at the very end (forgot the value) is left in place, not hoisted
    # bare, so Click errors at the right spot instead of a confusing front error.
    assert normalize_argv(["extract", "text", "--api-key"]) == ["extract", "text", "--api-key"]


def test_normalize_argv_leaves_command_options_in_place():
    assert normalize_argv(["verify", "claim", "--timeout", "5", "--json"]) == [
        "--json",
        "verify",
        "claim",
        "--timeout",
        "5",
    ]


def test_json_flag_after_command_produces_json(monkeypatch):
    # end-to-end: normalized argv flows through the app and yields JSON output
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(
        monkeypatch,
        FakeClient(assess_result=AssessResponse(claims=[AssessClaim(claim="c", verdict="True", confidence="high")])),
    )
    result = runner.invoke(app, normalize_argv(["assess", "c", "--json"]))
    assert result.exit_code == 0
    assert json.loads(result.stdout)["claims"][0]["verdict"] == "True"


def test_main_normalizes_argv_and_sets_no_color(monkeypatch):
    import importlib
    import os
    import sys
    import types

    ran = {}
    monkeypatch.setattr(
        importlib, "import_module", lambda name: types.SimpleNamespace(app=lambda: ran.setdefault("ok", True))
    )
    monkeypatch.setattr(sys, "argv", ["lenz", "extract", "x", "--no-color"])
    monkeypatch.delenv("NO_COLOR", raising=False)
    # This test is about argv, not encoding — don't let it reconfigure the
    # pytest process's real streams for the rest of the session.
    monkeypatch.setattr(cli_pkg, "force_utf8_streams", lambda: None)
    cli_pkg.main()
    assert ran["ok"] is True
    assert sys.argv == ["lenz", "--no-color", "extract", "x"]  # hoisted
    assert os.environ.get("NO_COLOR") == "1"


# ── `lenz help` (hidden alias) ───────────────────────────────────────────────
def test_help_command_shows_group_help():
    result = runner.invoke(app, ["help"])
    assert result.exit_code == 0
    assert "Usage:" in result.output


def _strip_ansi(s: str) -> str:
    import re

    return re.sub(r"\x1b\[[0-9;]*m", "", s)


def test_help_command_shows_subcommand_help():
    result = runner.invoke(app, ["help", "verify"])
    assert result.exit_code == 0
    # Strip ANSI: with color on (e.g. CI), Rich splits option names with escape
    # codes so "--resume" isn't a raw substring — assert on the rendered text.
    assert "--resume" in _strip_ansi(result.output)


def test_help_command_unknown_is_friendly():
    result = runner.invoke(app, ["help", "nope"])
    assert result.exit_code == 2
    assert "No such command" in result.output


# ── read_text_arg: no-arg must not hang on an interactive terminal ───────────
def test_read_text_arg_tty_no_arg_errors_not_hangs(monkeypatch):
    class _Tty:
        def isatty(self):
            return True

        def read(self):
            raise AssertionError("must not block on stdin when no arg + interactive tty")

    monkeypatch.setattr("sys.stdin", _Tty())
    with pytest.raises(CLIError) as exc:
        _run.read_text_arg(None)
    assert exc.value.code == "no_input"
    assert exc.value.exit_code == 2


def test_read_text_arg_piped_still_reads(monkeypatch):
    import io

    class _Pipe(io.StringIO):
        def isatty(self):
            return False

    monkeypatch.setattr("sys.stdin", _Pipe("piped claim"))
    assert _run.read_text_arg(None) == "piped claim"


# ── corrupt config must not brick the whole CLI ──────────────────────────────
def test_corrupt_config_does_not_traceback(monkeypatch, tmp_path):
    (tmp_path / "config.json").write_text("{not json")
    result = runner.invoke(app, ["--json", "config"])
    assert result.exit_code == 0  # degraded, not a traceback (was exit 1)
    assert json.loads(result.stdout)["key_source"] == "none"


def test_logout_recovers_corrupt_config(monkeypatch, tmp_path):
    (tmp_path / "config.json").write_text("{not json")
    result = runner.invoke(app, ["logout"])
    assert result.exit_code == 0
    assert not cfg.config_path().exists()


def test_logout_clears_stored_key(monkeypatch):
    cfg.save_api_key("lenz_tokill")
    assert cfg.resolve_api_key(None) == ("lenz_tokill", "file")
    result = runner.invoke(app, ["logout"])
    assert result.exit_code == 0
    assert cfg.resolve_api_key(None) == ("", "none")


def test_logout_preserves_base_url(monkeypatch):
    cfg.save_api_key("lenz_tokill")
    path = cfg.config_path()
    path.write_text(json.dumps({"api_key": "lenz_tokill", "base_url": "https://staging.lenz.io/api/v1"}))
    runner.invoke(app, ["logout"])
    assert cfg.resolve_base_url(None) == "https://staging.lenz.io/api/v1"
    assert cfg.resolve_api_key(None) == ("", "none")


def test_logout_no_key_is_friendly(monkeypatch):
    # Idempotent: clearing when nothing is stored exits clean, not an error.
    result = runner.invoke(app, ["logout"])
    assert result.exit_code == 0


def test_logout_json_warns_env_shadow(monkeypatch):
    cfg.save_api_key("lenz_tokill")
    monkeypatch.setenv("LENZ_API_KEY", "lenz_envstillset")
    result = runner.invoke(app, ["--json", "logout"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["status"] == "logged_out"
    assert payload["env_key_present"] is True


def test_config_command_masks_key(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "lenz_supersecretvalue")
    result = runner.invoke(app, ["--json", "config"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["key_source"] == "env"
    assert "supersecret" not in payload["api_key"]
    assert payload["api_key"].startswith("lenz_s")


# ── no-key path ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize("cmd", [["extract", "x"], ["assess", "x"], ["verify", "x"]])
def test_no_key_is_friendly_not_traceback(monkeypatch, cmd):
    _patch_client(monkeypatch, FakeClient())
    result = runner.invoke(app, ["--json", *cmd])
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["error"]["code"] == "no_api_key"
    assert "lenz login" in payload["error"]["fix"]


# ── --json success contract ─────────────────────────────────────────────────
def test_extract_json_success(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(
        monkeypatch,
        FakeClient(extract_result=ExtractedClaims(identified_claims=["Earth is round", "Sky is blue"])),
    )
    result = runner.invoke(app, ["--json", "extract", "some text"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["identified_claims"] == ["Earth is round", "Sky is blue"]


def test_extract_passes_focus_through(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = FakeClient(extract_result=ExtractedClaims(identified_claims=["c"]))
    _patch_client(monkeypatch, fake)
    result = runner.invoke(app, ["--json", "extract", "some text", "--focus", "market size"])
    assert result.exit_code == 0
    assert fake.extract_calls[-1]["focus"] == "market size"


def test_extract_language_flag_passes_through(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = FakeClient(extract_result=ExtractedClaims(identified_claims=["c"], language="de"))
    _patch_client(monkeypatch, fake)
    result = runner.invoke(app, ["--json", "extract", "some text", "--language", "AUTO"])
    assert result.exit_code == 0
    assert fake.extract_calls[-1]["language"] == "auto"
    assert json.loads(result.stdout)["language"] == "de"


def test_extract_omits_language_by_default(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = FakeClient(extract_result=ExtractedClaims(identified_claims=["c"]))
    _patch_client(monkeypatch, fake)
    result = runner.invoke(app, ["--json", "extract", "some text"])
    assert result.exit_code == 0
    assert fake.extract_calls[-1]["language"] == ""
    assert json.loads(result.stdout)["language"] is None


def test_extract_omits_focus_by_default(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = FakeClient(extract_result=ExtractedClaims(identified_claims=["c"]))
    _patch_client(monkeypatch, fake)
    result = runner.invoke(app, ["--json", "extract", "some text"])
    assert result.exit_code == 0
    assert fake.extract_calls[-1]["focus"] == ""


@pytest.mark.parametrize(
    "flags,expected",
    [([], None), (["--locate"], True), (["--no-locate"], False)],
)
def test_extract_locate_flag_passes_through(monkeypatch, flags, expected):
    """Unset stays ``None`` so the SDK sends nothing and the server default
    governs; either flag is passed as an explicit bool."""
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = FakeClient(extract_result=ExtractedClaims(identified_claims=["c"]))
    _patch_client(monkeypatch, fake)
    result = runner.invoke(app, ["--json", "extract", "some text", *flags])
    assert result.exit_code == 0
    assert fake.extract_calls[-1]["locate"] is expected


def test_extract_binary_file_routes_to_extract_file(monkeypatch, tmp_path):
    doc = tmp_path / "report.pdf"
    doc.write_bytes(b"%PDF-1.4 fake")
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = FakeClient(extract_result=ExtractedClaims(identified_claims=["c1", "c2"]))
    _patch_client(monkeypatch, fake)
    result = runner.invoke(app, ["--json", "extract", str(doc)])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["identified_claims"] == ["c1", "c2"]
    assert len(fake.extract_file_calls) == 1
    assert fake.extract_file_calls[0]["file"] == doc
    assert fake.extract_calls == []


def test_extract_pdf_page_range_flags(monkeypatch, tmp_path):
    doc = tmp_path / "report.pdf"
    doc.write_bytes(b"%PDF-1.4 fake")
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = FakeClient(extract_result=ExtractedClaims(identified_claims=["c1"]))
    _patch_client(monkeypatch, fake)
    result = runner.invoke(app, ["--json", "extract", str(doc), "--start-page", "2", "--end-page", "7"])
    assert result.exit_code == 0
    assert len(fake.extract_file_calls) == 1
    assert fake.extract_file_calls[0]["start_page"] == 2
    assert fake.extract_file_calls[0]["end_page"] == 7


def test_extract_page_range_rejected_for_non_pdf_or_missing_pdf(monkeypatch, tmp_path):
    docx = tmp_path / "report.docx"
    docx.write_bytes(b"PK\x03\x04fake")
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = FakeClient(extract_result=ExtractedClaims(identified_claims=["c1"]))
    _patch_client(monkeypatch, fake)
    res_docx = runner.invoke(app, ["--json", "extract", str(docx), "--start-page", "1"])
    assert res_docx.exit_code == 2
    assert json.loads(res_docx.stdout)["error"]["code"] == "invalid_usage"

    res_missing = runner.invoke(app, ["--json", "extract", str(tmp_path / "missing.pdf"), "--start-page", "1"])
    assert res_missing.exit_code == 2
    assert json.loads(res_missing.stdout)["error"]["code"] == "no_input"


def test_extract_binary_file_passes_flags(monkeypatch, tmp_path):
    doc = tmp_path / "slide.png"
    doc.write_bytes(b"\x89PNG fake")
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = FakeClient(extract_result=ExtractedClaims(identified_claims=["c"]))
    _patch_client(monkeypatch, fake)
    result = runner.invoke(
        app,
        ["--json", "extract", str(doc), "--focus", "growth", "--language", "DE", "--locate"],
    )
    assert result.exit_code == 0
    assert len(fake.extract_file_calls) == 1
    call = fake.extract_file_calls[0]
    assert call["file"] == doc
    assert call["focus"] == "growth"
    assert call["language"] == "de"
    assert call["locate"] is True


def test_extract_audio_file_dispatches_to_extract_file(monkeypatch, tmp_path):
    audio = tmp_path / "recording.mp3"
    audio.write_bytes(b"ID3fake audio")
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = FakeClient(extract_result=ExtractedClaims(identified_claims=["c"]))
    _patch_client(monkeypatch, fake)
    result = runner.invoke(app, ["--json", "extract", str(audio)])
    assert result.exit_code == 0
    assert len(fake.extract_file_calls) == 1
    assert fake.extract_file_calls[0]["file"] == audio
    assert fake.extract_calls == []


def test_extract_empty_binary_file_error(monkeypatch, tmp_path):
    empty_file = tmp_path / "empty.docx"
    empty_file.write_bytes(b"")
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = FakeClient(extract_result=ExtractedClaims(identified_claims=[]))
    _patch_client(monkeypatch, fake)
    result = runner.invoke(app, ["extract", str(empty_file)])
    assert result.exit_code == 2
    assert "File is empty:" in result.output
    assert "Pass a non-empty document or image file" in result.output
    assert fake.extract_file_calls == []


def test_extract_nonexistent_binary_file_stays_text(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = FakeClient(extract_result=ExtractedClaims(identified_claims=["c"]))
    _patch_client(monkeypatch, fake)
    result = runner.invoke(app, ["--json", "extract", "nonexistent.pdf"])
    assert result.exit_code == 0
    assert len(fake.extract_calls) == 1
    assert fake.extract_calls[0]["text"] == "nonexistent.pdf"
    assert fake.extract_file_calls == []


def test_extract_long_literal_text_ending_in_pdf_stays_text(monkeypatch):
    long_text = ("The company grew revenue by 40% in 2025. " * 10) + "See report.pdf"
    assert len(long_text) > 300
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = FakeClient(extract_result=ExtractedClaims(identified_claims=["c"]))
    _patch_client(monkeypatch, fake)
    result = runner.invoke(app, ["--json", "extract", long_text])
    assert result.exit_code == 0
    assert len(fake.extract_calls) == 1
    assert fake.extract_calls[0]["text"] == long_text
    assert fake.extract_file_calls == []


def test_extract_context_flag_passes_through_and_omits_when_unset(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = FakeClient(extract_result=ExtractedClaims(identified_claims=["c"]))
    _patch_client(monkeypatch, fake)

    res_with = runner.invoke(app, ["--json", "extract", "She won in 2024.", "--context", "  About Ada.  "])
    assert res_with.exit_code == 0, res_with.output
    assert fake.extract_calls[-1]["context"] == "  About Ada.  "

    res_without = runner.invoke(app, ["--json", "extract", "She won in 2024."])
    assert res_without.exit_code == 0, res_without.output
    assert "context" not in fake.extract_calls[-1]


def test_extract_context_flag_trims_and_sends_over_wire(monkeypatch):
    import respx

    from lenz_io import Lenz

    monkeypatch.setenv("LENZ_API_KEY", "lenz_test_key")
    monkeypatch.setattr(_run, "build_client", lambda **kw: Lenz(api_key="lenz_test_key"))
    with respx.mock(base_url="https://lenz.io/api/v1") as r:
        route = r.post("/extract").respond(200, json={"status": "ready", "claim": "Ada won in 2024."})
        result = runner.invoke(app, ["--json", "extract", "She won in 2024.", "--context", "  About Ada.  "])
    assert result.exit_code == 0, result.output
    body = json.loads(route.calls.last.request.content)
    assert body["context"] == "About Ada."


def test_extract_context_flag_rejected_for_binary_file_and_bare_url(monkeypatch, tmp_path):
    pdf = tmp_path / "report.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = FakeClient(extract_result=ExtractedClaims(identified_claims=["c"]))
    _patch_client(monkeypatch, fake)

    res_file = runner.invoke(app, ["--json", "extract", str(pdf), "--context", "Background"])
    assert res_file.exit_code == 2
    assert json.loads(res_file.stdout)["error"]["code"] == "invalid_usage"
    assert "--context is not supported for file uploads" in res_file.stdout
    assert fake.extract_file_calls == []

    for url in ("https://example.com/article", "HTTPS://example.com/article"):
        res_url = runner.invoke(app, ["--json", "extract", url, "--context", "Background"])
        assert res_url.exit_code == 2
        assert json.loads(res_url.stdout)["error"]["code"] == "invalid_usage"
        assert "--context is not supported for URL inputs" in res_url.stdout
    assert fake.extract_calls == []


@pytest.mark.parametrize("bad_context", ["", "   ", "x" * 1501])
def test_extract_context_flag_invalid_value_fails_before_network(monkeypatch, bad_context):
    import respx

    from lenz_io import Lenz

    monkeypatch.setenv("LENZ_API_KEY", "lenz_test_key")
    monkeypatch.setattr(_run, "build_client", lambda **kw: Lenz(api_key="lenz_test_key"))
    with respx.mock(base_url="https://lenz.io/api/v1", assert_all_called=False) as r:
        route = r.post("/extract").respond(200, json={"status": "ready", "claim": "A."})
        result = runner.invoke(app, ["--json", "extract", "She won in 2024.", "--context", bad_context])
    assert result.exit_code == 2
    assert json.loads(result.stdout)["error"]["code"] == "invalid_usage"
    assert route.call_count == 0


def _render_pretty(extracted):
    import io

    from rich.console import Console

    from lenz_io.cli.render import Output, render_extract

    buf = io.StringIO()
    out = Output(json_mode=False, no_color=True)
    out.json_mode = False
    out.console = Console(file=buf, no_color=True, width=200)
    render_extract(out, extracted)
    return buf.getvalue()


def test_extract_pretty_renders_positions():
    extracted = ExtractedClaims.model_validate(
        {
            "status": "ready",
            "claims": [
                {"claim": "A rose 5%.", "positions": [{"start": 0, "end": 11, "text": "A grew 5 %."}]},
                {"claim": "B fell [bold].", "positions": [{"start": 12, "end": 26, "text": "B fell [bold]."}]},
            ],
        }
    )
    text = _render_pretty(extracted)
    assert 'at 0-11: "A grew 5 %."' in text
    # The passage is the user's text: printed literally, never as markup.
    assert 'at 12-26: "B fell [bold]."' in text


def test_extract_pretty_shows_the_language_when_present():
    with_lang = ExtractedClaims.model_validate({"status": "ready", "claims": [{"claim": "A."}], "language": "de"})
    assert "Language: de" in _render_pretty(with_lang)
    without = ExtractedClaims.model_validate({"status": "ready", "claims": [{"claim": "A."}]})
    assert "Language:" not in _render_pretty(without)


def test_extract_pretty_renders_url_positions_without_a_span():
    extracted = ExtractedClaims.model_validate(
        {
            "status": "ready",
            "claims": [{"claim": "A rose 5%.", "positions": [{"start": None, "end": None, "text": "A grew 5 %."}]}],
        }
    )
    text = _render_pretty(extracted)
    assert 'at "A grew 5 %."' in text


def test_extract_pretty_without_locations_prints_no_positions():
    text = _render_pretty(ExtractedClaims.model_validate({"status": "ready", "claims": [{"claim": "A rose 5%."}]}))
    assert " at " not in text


def test_extract_pretty_renders_no_match_distinctly():
    """no_match must not read as 'nothing to check here' — the document HAD
    claims, they just fell outside the focus."""
    import io

    from rich.console import Console

    from lenz_io.cli.render import Output, render_extract

    extracted = ExtractedClaims.model_validate({"status": "no_match", "claim": "", "identified_claims": []})
    buf = io.StringIO()
    out = Output(json_mode=False, no_color=True)
    out.json_mode = False
    out.console = Console(file=buf, no_color=True, width=100)
    render_extract(out, extracted)
    text = buf.getvalue()
    assert "No claims matched the focus." in text
    assert "No verifiable claim" not in text


def test_extract_pretty_still_says_no_claim_without_a_focus():
    import io

    from rich.console import Console

    from lenz_io.cli.render import Output, render_extract

    extracted = ExtractedClaims.model_validate({"status": "not_a_claim", "claim": "", "identified_claims": []})
    buf = io.StringIO()
    out = Output(json_mode=False, no_color=True)
    out.json_mode = False
    out.console = Console(file=buf, no_color=True, width=100)
    render_extract(out, extracted)
    assert "No verifiable claim" in buf.getvalue()


def test_extract_reads_stdin(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(monkeypatch, FakeClient(extract_result=ExtractedClaims(identified_claims=["c"])))
    result = runner.invoke(app, ["--json", "extract", "-"], input="piped text")
    assert result.exit_code == 0


def test_extract_pretty_renders_atomic_claim():
    """A single claim comes back as a list of one — the pretty renderer must
    surface it (regression: it used to print 'no claims found')."""
    import io

    from rich.console import Console

    from lenz_io.cli.render import Output, render_extract

    extracted = ExtractedClaims.model_validate(
        {
            "claims": [{"claim": "Einstein won the 1921 Nobel Prize in Physics."}],
        }
    )
    buf = io.StringIO()
    out = Output(json_mode=False, no_color=True)
    out.json_mode = False  # force pretty even though the test stdout isn't a tty
    out.console = Console(file=buf, no_color=True, width=100)
    render_extract(out, extracted)
    text = buf.getvalue()
    assert "Einstein won the 1921 Nobel Prize" in text
    assert "No verifiable claim" not in text


def test_extract_pretty_multi_claim_includes_primary():
    """Every claim in ``claims`` is rendered, the first included (regression:
    the primary used to be dropped from the list and only shown in the verify
    hint)."""
    import io

    from rich.console import Console

    from lenz_io.cli.render import Output, render_extract

    extracted = ExtractedClaims.model_validate(
        {
            "claims": [{"claim": "The Earth is flat."}, {"claim": "Ruby is harder than diamond."}],
        }
    )
    buf = io.StringIO()
    out = Output(json_mode=False, no_color=True)
    out.json_mode = False
    out.console = Console(file=buf, no_color=True, width=100)
    render_extract(out, extracted)
    text = buf.getvalue()
    assert "The Earth is flat." in text  # primary not dropped
    assert "Ruby is harder than diamond." in text
    assert "2 claim" in text  # counted as two, not one
    # no single 'Verify it:' hint when there are multiple claims (it was orphaned)
    assert "Verify it:" not in text


# ── render layer (pretty / TTY output) ───────────────────────────────────────
def _pretty_output():
    """An ``Output`` forced into pretty mode with both consoles captured.

    Returns ``(out, buf)``. Used directly by tests that drive something taking
    an ``Output`` but returning nothing renderable (the batch pollers), and by
    ``_render`` below.
    """
    import io

    from rich.console import Console

    from lenz_io.cli.render import Output

    buf = io.StringIO()
    out = Output(json_mode=False, no_color=True)
    out.json_mode = False
    out.console = Console(file=buf, no_color=True, width=100)
    out.err = Console(file=buf, no_color=True, width=100)
    return out, buf


def _render(fn, *args, **kwargs):
    """Run a render_* function in pretty mode, capturing both consoles."""
    out, buf = _pretty_output()
    fn(out, *args, **kwargs)
    return buf.getvalue()


def _render_renderable(renderable, width=100):
    """Render a bare Rich renderable (a Table, a Spinner) to plain text."""
    import io

    from rich.console import Console

    buf = io.StringIO()
    Console(file=buf, no_color=True, width=width).print(renderable)
    return buf.getvalue()


def test_render_assess_shows_verdict():
    from lenz_io.cli.render import render_assess

    resp = AssessResponse(
        claims=[
            AssessClaim(
                claim="The sky is green",
                verdict="False",
                confidence="high",
                verification_url="https://lenz.io/api/v1/verifications/abcd1234",
            )
        ]
    )
    text = _render(render_assess, resp)
    assert "False" in text and "The sky is green" in text


def test_render_assess_prints_the_reviewers_notes():
    """A row's rationale prints under its verdict; the deprecated ``dissent``
    is never printed, even when a payload carries one; a row with no rationale
    prints no extra line."""
    from lenz_io.cli.render import render_assess

    out = _render(
        render_assess,
        AssessResponse(
            claims=[
                AssessClaim(
                    claim="Bilingual children develop stronger executive function.",
                    verdict="Mixed",
                    confidence="low",
                    rationale="Some studies find an advantage; large replications find little.",
                    dissent="Recent large-sample studies find no reliable advantage.",
                ),
                AssessClaim(claim="Water boils at 100 °C at sea level.", verdict="True", confidence="high"),
            ]
        ),
    )
    assert "Some studies find an advantage" in out
    assert "One reviewer disagreed:" not in out
    assert "no reliable advantage" not in out


def test_render_assess_lists_the_claims_it_did_not_check():
    from lenz_io.cli.render import render_assess

    out = _render(
        render_assess,
        AssessResponse(
            claims=[AssessClaim(claim="The plant employed 210 people.", verdict="True", confidence="high")],
            more_claims=["The plant opened in [bold]1967[/bold]."],
        ),
    )
    assert "Not checked (1 more claim found" in out
    assert "The plant opened in [bold]1967[/bold]." in out  # model text, no markup


def test_render_assess_without_more_claims_prints_no_section():
    from lenz_io.cli.render import render_assess

    out = _render(render_assess, AssessResponse(claims=[AssessClaim(claim="x", verdict="True", confidence="high")]))
    assert "Not checked" not in out


def test_render_assess_no_claims():
    """Genuine non-claim → a clean 'No claim found.'.
    The raw server `error` is NOT leaked into pretty output (it stays in --json)."""
    from lenz_io.cli.render import render_assess

    out = _render(
        render_assess,
        AssessResponse(claims=[], error="No verifiable claim detected", error_code="no_claim"),
    )
    assert "No claim found." in out
    assert "No verifiable claim detected" not in out  # raw server wording suppressed in pretty mode


def test_render_assess_list_rows_show_hint_and_also_found():
    """List-form rows: an Error row names its cause instead of a confidence
    and prints its hint; a compound row lists the claims it did not assess
    under 'also found:'; a plain row prints neither."""
    from lenz_io.cli.render import render_assess

    out = _render(
        render_assess,
        AssessResponse.model_validate(
            {
                "status": "ok",
                "claims": [
                    {
                        "claim": "Water boils at 100 °C at sea level.",
                        "status": "completed",
                        "verdict": "True",
                        "confidence": "high",
                        "failure": None,
                        "more_claims": [],
                    },
                    {
                        "claim": "Bilingual children develop stronger executive function.",
                        "status": "completed",
                        "verdict": "Mixed",
                        "confidence": "medium",
                        "failure": None,
                        "more_claims": ["Bilingual children learn to read later than monolingual peers."],
                    },
                    {
                        "claim": "this is fine",
                        "status": "failed",
                        "verdict": None,
                        "confidence": None,
                        "failure": {
                            "code": "no_checkable_claim",
                            "hint": "No factual statement that can be checked against evidence was found in the input.",
                        },
                        "more_claims": [],
                    },
                    {
                        "claim": "The Eiffel Tower is 330 metres tall.",
                        "status": "failed",
                        "verdict": None,
                        "confidence": None,
                        "failure": {
                            "code": "timeout",
                            "hint": "This item was not processed inside the call's time budget; nothing was charged.",
                        },
                        "more_claims": [],
                    },
                ],
            }
        ),
    )
    lines = out.splitlines()
    assert lines[0].startswith("True (high) — Water boils")
    assert "also found:" in out
    assert "Bilingual children learn to read later than monolingual peers." in out
    assert "Assessed the main claim only." in out
    assert "Error (no_claim) — this is fine" in out
    assert "No factual statement that can be checked" in out
    assert "Error (timeout) — The Eiffel Tower" in out
    assert "not processed inside the call's time budget" in out
    # The plain row gets no hint / no 'also found:' line under it.
    assert "also found:" not in lines[0] and "also found:" not in lines[1]
    assert lines[1].startswith("Mixed (medium)")


def test_render_verification_full():
    from lenz_io.cli.render import render_verification

    text = _render(render_verification, _verification())
    assert "False" in text  # verdict
    assert "Nope." in text  # executive summary
    # Compare the parsed host, not a substring: "https://a.test" is also a
    # substring of "https://a.test.evil.example" (CodeQL
    # py/incomplete-url-substring-sanitization).
    hosts = {urlparse(u).hostname for u in re.findall(r"https://\S+", text)}
    assert "a.test" in hosts  # a source url
    assert "verification_id: v-1" in text


def test_render_verification_none_errors():
    from lenz_io.cli.render import render_verification

    with pytest.raises(SystemExit):
        _render(render_verification, None)


def test_render_config_shows_source_and_masked_key():
    from lenz_io.cli.render import render_config

    text = _render(
        render_config,
        {
            "key_source": "file",
            "api_key": "lenz_x…1234",
            "base_url": "https://lenz.io/api/v1",
            "config_file": "/tmp/c.json",
        },
    )
    assert "file" in text and "lenz_x…1234" in text and "https://lenz.io/api/v1" in text


def test_render_extract_no_claim_found():
    from lenz_io.cli.render import render_extract

    text = _render(render_extract, ExtractedClaims.model_validate({"identified_claims": [], "claim": ""}))
    assert "No verifiable claim found" in text


def test_assess_json_success(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = _patch_client(
        monkeypatch,
        FakeClient(assess_result=AssessResponse(claims=[AssessClaim(claim="c", verdict="False", confidence="high")])),
    )
    result = runner.invoke(app, ["--json", "assess", "c"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["claims"][0]["verdict"] == "False"
    # One positional → the single form, exactly as before.
    assert fake.assess_calls == [{"claim": "c", "claims": None, "language": "", "timeout": None}]


def test_assess_several_positionals_use_the_list_form(monkeypatch):
    """`lenz assess "a" "b" "c"` is one call with `claims=[...]` — one row per
    claim, in order — not three calls and not one concatenated claim."""
    monkeypatch.setenv("LENZ_API_KEY", "k")
    rows = [
        AssessClaim(claim="a", verdict="True", confidence="high"),
        AssessClaim(
            claim="b", verdict="Error", confidence="low", error_code="no_claim", hint="Send one factual claim."
        ),
        AssessClaim(claim="c", verdict="False", confidence="medium"),
    ]
    fake = _patch_client(monkeypatch, FakeClient(assess_result=AssessResponse(claims=rows)))
    result = runner.invoke(app, ["--json", "assess", "a", "b", "c"])
    assert result.exit_code == 0, result.stdout
    assert fake.assess_calls == [{"claim": "", "claims": ["a", "b", "c"], "language": "", "timeout": None}]
    payload = json.loads(result.stdout)
    assert [row["claim"] for row in payload["claims"]] == ["a", "b", "c"]
    assert payload["claims"][1]["error_code"] == "no_claim"
    assert payload["claims"][1]["hint"] == "Send one factual claim."


def _usage(**kw):
    """Build a Usage with the pool + per-capability projections the server sends."""
    verify = UsageCapacity(**kw.pop("verify", {}))
    ask = UsageCapacity(**kw.pop("ask", {}))
    assess = UsageCapacity(**kw.pop("assess", {}))
    extract = UsageExtract(**kw.pop("extract", {}))
    credits = UsageCredits(**kw.pop("credits", {}))
    costs = kw.pop("costs", {})
    return Usage(verify=verify, ask=ask, assess=assess, extract=extract, credits=credits, costs=costs, **kw)


def _pool_usage(**overrides):
    """The live Pro-plan shape: 5,070 checks left; every action costs 1 check."""
    payload = {
        "plan": "pro",
        "quota_resets_at": "2026-09-01",
        "credits": {"total": 5200, "used": 130, "remaining": 5070, "extra": 200, "resets_at": "2026-09-01"},
        "costs": {"verify": 1, "assess": 1, "extract": 1},
        "verify": {"quota_used": 130, "quota_total": 5200, "quota_remaining": 5070, "bonus": 200, "remaining": 5070},
        "assess": {"quota_used": 130, "quota_total": 5200, "quota_remaining": 5070, "bonus": 200, "remaining": 5070},
        "extract": {"calls_today": 4, "daily_limit": 1000},
    }
    payload.update(overrides)
    return _usage(**payload)


def _render_usage_text(u):
    """Render the human view to a string. CliRunner forces json_mode (non-tty
    stdout), so pretty tests render directly."""
    import io

    from rich.console import Console

    from lenz_io.cli.render import Output, render_usage

    buf = io.StringIO()
    out = Output(json_mode=False, no_color=True)
    out.json_mode = False  # force pretty even though the test stdout isn't a tty
    out.console = Console(file=buf, no_color=True, width=100)
    render_usage(out, u)
    return buf.getvalue()


def test_usage_json_success(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(monkeypatch, FakeClient(usage_result=_pool_usage()))
    result = runner.invoke(app, ["--json", "usage"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["plan"] == "pro"
    # The balance and the price list — the authoritative pair.
    assert payload["credits"]["remaining"] == 5070
    assert payload["credits"]["bonus"] == 200
    assert payload["costs"] == {"verify": 1, "assess": 1, "extract": 1}
    # Projections of that one pool, in each capability's unit.
    assert payload["verify"]["remaining"] == 5070
    assert payload["verify"]["bonus"] == 200
    assert payload["assess"]["remaining"] == 5070
    assert payload["extract"]["calls_today"] == 4
    # The deprecated alias is still emitted (the server keeps sending it to existing callers)
    # and dumping it must not warn — see tests/test_usage_models.py.
    assert payload["verify"]["credits"] == 200


def test_usage_pretty_leads_with_the_credit_balance():
    """One pool funds everything at 1 action = 1 check, so the balance is the
    single headline with quota and extra breakdown — no retired Verify/Assess split."""
    text = _render_usage_text(_pool_usage())
    assert "pro plan" in text
    assert "5070 checks left" in text
    assert "130 / 5200 quota + 200 extra · 1 check each" in text
    assert "verifications" not in text
    assert "assessments" not in text
    assert "Verify:" not in text
    assert "Assess:" not in text
    assert "Ask:" not in text
    assert text.index("checks left") < text.index("Extract:")
    assert "4 / 1000 today" in text
    assert "1 check when statements are found; 0 if empty or cached" in text
    assert "free" not in text
    assert "credit" not in text.lower()
    # Humanized: absolute date always present; the relative prefix ("in N days")
    # is wall-clock-dependent so isn't asserted here (see _humanize_reset unit test).
    assert "Checks reset" in text
    assert "Sep 1, 2026" in text


def test_usage_pretty_singularizes_a_lone_check():
    text = _render_usage_text(
        _pool_usage(
            credits={"total": 100, "used": 99, "remaining": 1, "bonus": 0, "resets_at": "2026-09-01"},
            verify={"quota_used": 99, "quota_total": 100, "quota_remaining": 1, "remaining": 1},
            assess={"quota_used": 99, "quota_total": 100, "quota_remaining": 1, "remaining": 1},
        )
    )
    assert "1 check left" in text
    assert "99 / 100 quota · 1 check each" in text
    balance_line = next(ln for ln in text.splitlines() if "check left" in ln)
    assert "extra" not in balance_line
    assert "verification" not in text
    assert "assessment" not in text


def test_usage_pretty_renders_when_costs_are_omitted():
    text = _render_usage_text(_pool_usage(costs={}))
    assert "5070 checks left" in text
    assert "130 / 5200 quota + 200 extra · 1 check each" in text


def test_usage_pretty_omits_flat_price_when_server_reports_non_unit_costs():
    """On a server with non-1 capability costs, omit the flat '1 check each' tail."""
    text = _render_usage_text(_pool_usage(costs={"verify": 10, "assess": 1}))
    assert "5070 checks left" in text
    assert "130 / 5200 quota + 200 extra" in text
    assert "1 check each" not in text


def test_usage_pretty_does_not_print_legacy_tier_or_depth_notes():
    """Usage output shows one unified check balance without retired Verify/Assess rows or depth notes."""
    text = _render_usage_text(_pool_usage(cost_options={"verify": {"depth": {"standard": 1, "low": 1}}}))
    assert "1 check each" in text
    assert "depth" not in text
    assert "Verify" not in text
    assert "Assess" not in text
    assert "verify_low" not in text


def test_usage_pretty_never_reads_the_deprecated_alias():
    """The renderer must read `credits.extra` and each block's `bonus`, never the
    deprecated `credits.bonus` or a block's `credits` alias — otherwise every
    `lenz usage` run prints a DeprecationWarning."""
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        text = _render_usage_text(_pool_usage())
    assert "200 extra" in text


def test_usage_pretty_without_a_pool_prints_no_balance_or_rows():
    """A body with no `credits` block: print the plan, not a confident '0 checks left'."""
    text = _render_usage_text(_usage(plan="plus", extract={"calls_today": 0, "daily_limit": 1000}))
    assert "checks left" not in text
    assert "credits left" not in text
    assert "Verify:" not in text
    assert "plus plan" in text and "0 / 1000 today" in text


@pytest.mark.parametrize(
    "iso,expected",
    [
        # relative buckets (now pinned to 2026-06-25T12:00 UTC)
        ("2026-07-01T00:00:00+00:00", "in 6 days (Jul 1, 2026)"),
        ("2026-06-25T13:00:00+00:00", "in 1 hour (Jun 25, 2026)"),
        ("2026-06-25T12:10:00+00:00", "in 10 minutes (Jun 25, 2026)"),
        ("2026-06-25T12:00:30+00:00", "in under a minute (Jun 25, 2026)"),
        ("2026-06-27T06:00:00+00:00", "tomorrow (Jun 27, 2026)"),  # 42h → not "in 2 days" yet
        # already past → bare absolute, no awkward "in -N"
        ("2026-06-20T00:00:00+00:00", "Jun 20, 2026"),
        # date-only (no tz) is assumed UTC and still parses
        ("2026-07-01", "in 6 days (Jul 1, 2026)"),
        # Z suffix normalized
        ("2026-07-01T00:00:00Z", "in 6 days (Jul 1, 2026)"),
        # unparseable → echoed verbatim (lax/forward-compatible)
        ("whenever", "whenever"),
    ],
)
def test_humanize_reset(iso, expected):
    from datetime import datetime, timezone

    from lenz_io.cli.render import _humanize_reset

    now = datetime(2026, 6, 25, 12, 0, 0, tzinfo=timezone.utc)
    assert _humanize_reset(iso, now=now) == expected


def test_usage_pretty_unlimited_extract():
    """unlimited extract → 'unlimited', not 'N / 0 today'."""
    import io

    from rich.console import Console

    from lenz_io.cli.render import Output, render_usage

    buf = io.StringIO()
    out = Output(json_mode=False, no_color=True)
    out.json_mode = False
    out.console = Console(file=buf, no_color=True, width=100)
    render_usage(out, _usage(plan="scale", extract={"unlimited": True}))
    text = buf.getvalue()
    assert "Extract:" in text
    assert "unlimited" in text
    assert "/ 0 today" not in text


def test_usage_needs_key(monkeypatch):
    _patch_client(monkeypatch, FakeClient())
    result = runner.invoke(app, ["--json", "usage"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"]["code"] == "no_api_key"


# ── --json error contract + corrected status codes ──────────────────────────
@pytest.mark.parametrize(
    "exc,code,status",
    [
        (LenzQuotaExceededError(message="no credits", status_code=403), "no_credits", 403),
        (LenzAuthError(message="bad key", status_code=401), "unauthorized", 401),
        (LenzRateLimitError(message="slow down", status_code=429), "rate_limited", 429),
    ],
)
def test_error_mapping_json(monkeypatch, exc, code, status):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(monkeypatch, FakeClient(raises={"extract": exc}))
    result = runner.invoke(app, ["--json", "extract", "x"])
    assert result.exit_code == 1
    err = json.loads(result.stdout)["error"]
    assert err["code"] == code
    assert err["status"] == status


# ── verify lifecycle ────────────────────────────────────────────────────────
def _verification():
    return Verification(
        verification_id="v-1",
        verdict="False",
        confidence="high",
        lenz_score=1,
        executive_summary="Nope.",
        sources=[Source(title="A", url="https://a.test"), Source(title="B", url="https://b.test")],
    )


def test_verify_happy_path(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = _patch_client(
        monkeypatch,
        FakeClient(statuses=[TaskStatus(status="completed", result=_verification())]),
    )
    result = runner.invoke(app, ["--json", "verify", "claim"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["verdict"] == "False"
    # idempotency key is sent on submit (avoids dup paid pipeline on retry)
    assert "idempotency_key" in fake.verify_calls[0][1]


def test_verify_depth_flag_maps_through(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = _patch_client(
        monkeypatch,
        FakeClient(statuses=[TaskStatus(status="completed", result=_verification())]),
    )
    result = runner.invoke(app, ["--json", "verify", "claim", "--depth", "low"])
    assert result.exit_code == 0
    assert fake.verify_calls[0][1]["depth"] == "low"


def test_verify_depth_omitted_sends_empty(monkeypatch):
    """No --depth → "" so the client leaves the key off the request body."""
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = _patch_client(
        monkeypatch,
        FakeClient(statuses=[TaskStatus(status="completed", result=_verification())]),
    )
    result = runner.invoke(app, ["--json", "verify", "claim"])
    assert result.exit_code == 0
    assert fake.verify_calls[0][1]["depth"] == ""


def test_verify_depth_rejects_unknown_value(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(monkeypatch, FakeClient())
    result = runner.invoke(app, ["--json", "verify", "claim", "--depth", "deep"])
    assert result.exit_code == 2
    assert json.loads(result.stdout)["error"]["code"] == "invalid_depth"


def test_verify_multi_claim_with_preselect(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = _patch_client(
        monkeypatch,
        FakeClient(
            statuses=[
                TaskStatus(
                    status="needs_input",
                    reason="multi_claim",
                    claims=[CandidateClaim(text="claim A"), CandidateClaim(text="claim B")],
                ),
                TaskStatus(status="completed", result=_verification()),
            ],
        ),
    )
    # --claim 2 (1-based) → select by the claim's TEXT as a one-element list
    # (/select is list-only and fans out one pipeline per pick). No hang.
    result = runner.invoke(app, ["--json", "verify", "blob", "--claim", "2"])
    assert result.exit_code == 0
    assert fake.select_calls == [("t-1", ["claim B"])]
    assert json.loads(result.stdout)["verdict"] == "False"


def test_verify_json_needs_input_emits_and_exits(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(
        monkeypatch,
        FakeClient(
            statuses=[
                TaskStatus(
                    status="needs_input",
                    reason="multi_claim",
                    claims=[CandidateClaim(text="A"), CandidateClaim(text="B")],
                ),
            ],
        ),
    )
    # No --claim and json mode → emit the needs_input object, exit 3, never hang
    result = runner.invoke(app, ["--json", "verify", "blob"])
    assert result.exit_code == 3
    payload = json.loads(result.stdout)
    assert payload["status"] == "needs_input"
    assert payload["reason"] == "multi_claim"
    assert len(payload["claims"]) == 2
    # Deprecated compatibility keys: present, always empty.
    assert payload["candidates"] == []
    assert payload["similar"] == []


def test_verify_failed(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(monkeypatch, FakeClient(statuses=[TaskStatus(status="failed", error="pipeline boom")]))
    result = runner.invoke(app, ["--json", "verify", "claim"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"]["code"] == "pipeline_failed"


def test_resume_expired_task_is_friendly(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = FakeClient(
        raises={"get_status": LenzAuthError(message="Task not found.", status_code=404)},
        verifications=_FakeVerifications(error=LenzAuthError(message="not found", status_code=404)),
    )
    _patch_client(monkeypatch, fake)
    result = runner.invoke(app, ["--json", "verify", "--resume", "t-gone"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"]["code"] == "not_found"


def test_resume_multi_claim_detach_emits_task_ids(monkeypatch):
    """`verify --resume <id> --claim all --detach` must resolve the pause and
    print the spawned task_ids WITHOUT block-polling. Regression: `detach` was
    dropped between `_resume` and `_poll`, so it ran the live batch instead."""
    monkeypatch.setenv("LENZ_API_KEY", "k")
    claims = [CandidateClaim(text="A is true."), CandidateClaim(text="B is false.")]
    fake = _patch_client(
        monkeypatch,
        FakeClient(
            statuses=[
                TaskStatus(status="needs_input", reason="multi_claim", claims=claims),
                TaskStatus(status="needs_input", reason="multi_claim", claims=claims),
            ]
        ),
    )
    result = runner.invoke(app, ["--json", "verify", "--resume", "t-parent", "--claim", "all", "--detach"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert [p["status"] for p in payload] == ["submitted", "submitted"]  # detached, not polled
    # select() resolved the EXISTING parent task with both claim texts.
    assert fake.select_calls == [("t-parent", ["A is true.", "B is false."])]


def test_resume_falls_back_to_verification_id(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = FakeClient(
        raises={"get_status": LenzAuthError(message="Task not found.", status_code=404)},
        verifications=_FakeVerifications(mapping={"v-1": _verification()}),
    )
    _patch_client(monkeypatch, fake)
    result = runner.invoke(app, ["--json", "verify", "--resume", "v-1"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["verdict"] == "False"


# ── status (non-interactive single poll) ────────────────────────────────────
# Pretty-output tests render directly (CliRunner's stdout isn't a tty → json is
# forced); the runner is used only for the --json contract and error paths.
def test_render_status_processing_shows_friendly_step():
    from lenz_io.cli.render import render_task_status

    out = _render(render_task_status, TaskStatus(status="processing", progress={"step": "research"}))
    assert "processing" in out
    assert "Gathering evidence" in out  # friendly label, not raw 'research'


def test_render_status_completed_points_to_show():
    """A completed task renders the verdict and routes to `lenz show` for the
    full report — status stays lightweight."""
    from lenz_io.cli.render import render_task_status

    out = _render(render_task_status, TaskStatus(status="completed", result=_verification()))
    assert "False" in out
    assert "lenz show v-1" in out


def test_render_status_failed_shows_error():
    from lenz_io.cli.render import render_task_status

    out = _render(render_task_status, TaskStatus(status="failed", error="pipeline boom"))
    assert "failed" in out
    assert "pipeline boom" in out


def test_render_status_failed_falls_back_to_detail():
    """`error` empty → fall back through failure_detail → failure_reason → default."""
    from lenz_io.cli.render import render_task_status

    out = _render(render_task_status, TaskStatus(status="failed", failure_detail="detail boom"))
    assert "detail boom" in out
    out2 = _render(render_task_status, TaskStatus(status="failed"))
    assert "Verification failed." in out2  # bare default when all reasons empty


def test_render_status_completed_without_result():
    """A completed task whose result didn't deserialize prints bare 'completed'
    and no `lenz show` pointer (there's no id to show)."""
    from lenz_io.cli.render import render_task_status

    out = _render(render_task_status, TaskStatus(status="completed", result=None))
    assert "completed" in out
    assert "lenz show" not in out


def test_render_status_unknown_state_echoes():
    """An unexpected/new server status echoes verbatim (lax-forward-compatible)
    rather than crashing — the `else` fallback branch."""
    from lenz_io.cli.render import render_task_status

    assert "queued" in _render(render_task_status, TaskStatus(status="queued"))


def test_render_status_needs_input_lists_claims_and_resume():
    import io

    from rich.console import Console

    from lenz_io.cli.render import Output, render_task_status

    buf = io.StringIO()
    out = Output(json_mode=False, no_color=True)
    out.json_mode = False
    out.console = Console(file=buf, no_color=True, width=100)
    st = TaskStatus(
        status="needs_input",
        reason="multi_claim",
        claims=[CandidateClaim(text="Dogs eat meat."), CandidateClaim(text="The Earth is flat.")],
    )
    render_task_status(out, st, task_id="t-42")
    text = buf.getvalue()
    assert "needs input" in text
    assert "Dogs eat meat." in text and "The Earth is flat." in text
    # hint carries the real task_id AND the non-interactive resolver flags
    assert "lenz verify --resume t-42" in text
    assert "--claim" in text and "--detach" in text


def test_status_json_emits_raw(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(monkeypatch, FakeClient(statuses=[TaskStatus(status="processing", progress={"step": "framing"})]))
    result = runner.invoke(app, ["--json", "status", "t-1"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["status"] == "processing"
    assert payload["progress"]["step"] == "framing"


def test_status_404_is_friendly(monkeypatch):
    """A 404 means a wrong/expired task_id — point at `lenz show`, and don't echo
    the (32-char) task_id into the show command (it'd just 404 again)."""
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(
        monkeypatch,
        FakeClient(raises={"get_status": LenzAuthError(message="Task not found.", status_code=404)}),
    )
    result = runner.invoke(app, ["--json", "status", "deadbeefdeadbeef"])
    assert result.exit_code == 1
    err = json.loads(result.stdout)["error"]
    assert err["code"] == "not_found"
    assert "lenz show <verification_id>" in err["message"]
    assert "lenz show deadbeefdeadbeef" not in err["message"]


# ── show (full verification dossier) ─────────────────────────────────────────
def _full_verification():
    return Verification(
        verification_id="ab12cd34",
        claim="The Earth is flat.",
        verdict="False",
        confidence="high",
        lenz_score=1,
        executive_summary="It is an oblate spheroid.",
        warnings=["absolute wording"],
        sources=[Source(title=f"S{i}", url=f"https://s{i}.test") for i in range(12)],
        audit=Audit(
            adjudication_summary="Consensus: false.",
            panel_agreement="unanimous",
            assessments=[
                Assessment(
                    panelist_name="Reviewer A",
                    focus_area="Sources, evidence fit and wording",
                    score=2,
                    reasoning="bad",
                )
            ],
            debate_pro=DebateSide(role="pro", argument="pro arg", rebuttal="pro reb"),
            debate_con=DebateSide(role="con", argument="con arg", rebuttal="con reb"),
        ),
    )


def test_render_show_full_dossier():
    from lenz_io.cli.render import render_verification_full

    out = _render(render_verification_full, _full_verification())
    assert "False" in out
    assert "The Earth is flat." in out
    assert "Warnings (1):" in out and "absolute wording" in out
    assert "Sources (12):" in out  # ALL sources, not capped at 8
    assert "S11" in out  # the 12th source rendered (concise view caps at 8)
    # audit block: panel + debate
    assert "Panel" in out and "Reviewer A" in out
    assert "Panel Review" in out and "Consensus: false." in out
    assert "PRO" in out and "pro arg" in out
    assert "CON" in out and "con arg" in out


def test_render_show_concise_omits_panel():
    import io

    from rich.console import Console

    from lenz_io.cli.render import Output, render_verification_full

    buf = io.StringIO()
    out = Output(json_mode=False, no_color=True)
    out.json_mode = False
    out.console = Console(file=buf, no_color=True, width=100)
    render_verification_full(out, _full_verification(), concise=True)
    text = buf.getvalue()
    assert "False" in text
    assert "It is an oblate spheroid." in text
    assert "Panel" not in text  # concise drops the audit block
    assert "PRO" not in text
    assert "S11" not in text  # concise caps sources at 8


# ── suggested_rewrite: one line under the key finding ──────────────────────
_REWRITE = "The Earth is an oblate spheroid."


def _with_rewrite(v, *, key_finding="The Earth is round."):
    return v.model_copy(
        update={
            "key_finding": key_finding,
            "suggested_rewrite": _REWRITE,
        }
    )


@pytest.mark.parametrize("renderer", ["render_verification", "render_verification_full"])
def test_a_suggested_rewrite_prints_under_the_key_finding(renderer):
    from lenz_io.cli import render

    text = _render(getattr(render, renderer), _with_rewrite(_full_verification()))
    assert f"Suggested rewrite: {_REWRITE}" in text
    lines = text.splitlines()
    at = lines.index(f"Suggested rewrite: {_REWRITE}")
    assert lines[at - 1] == "The Earth is round."  # directly under the key finding


@pytest.mark.parametrize("renderer", ["render_verification", "render_verification_full"])
def test_no_suggested_rewrite_prints_no_line(renderer):
    from lenz_io.cli import render

    text = _render(getattr(render, renderer), _full_verification())
    assert "Suggested rewrite" not in text


def test_a_suggested_rewrite_without_a_key_finding_still_prints_on_its_own_line():
    from lenz_io.cli.render import render_verification

    text = _render(render_verification, _with_rewrite(_full_verification(), key_finding=""))
    assert f"Suggested rewrite: {_REWRITE}" in text


def test_a_suggested_rewrite_is_printed_as_text_not_markup():
    """The rewrite is claim text; a bracket in it must not be read as Rich markup."""
    from lenz_io.cli.render import render_verification

    v = _full_verification().model_copy(update={"suggested_rewrite": "Rates rose [bold]2%[/bold] in 2024."})
    text = _render(render_verification, v)
    assert "Rates rose [bold]2%[/bold] in 2024." in text


def test_the_batch_block_carries_the_suggested_rewrite():
    v = _with_rewrite(_verification(), key_finding="Sharks do get cancer.")
    text = _details([("t-1", "c")], {"t-1": TaskStatus(status="completed", result=v)})
    assert "Sharks do get cancer." in text
    assert f"Suggested rewrite: {_REWRITE}" in text


def test_the_batch_block_without_a_rewrite_prints_no_line():
    text = _details([("t-1", "c")], {"t-1": TaskStatus(status="completed", result=_verification())})
    assert "Suggested rewrite" not in text


def test_show_json_carries_the_suggested_rewrite(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(
        monkeypatch,
        FakeClient(verifications=_FakeVerifications(mapping={"ab12cd34": _with_rewrite(_full_verification())})),
    )
    result = runner.invoke(app, ["--json", "show", "ab12cd34"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["suggested_rewrite"] == _REWRITE


def test_show_json_emits_full_object(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(
        monkeypatch,
        FakeClient(verifications=_FakeVerifications(mapping={"ab12cd34": _full_verification()})),
    )
    result = runner.invoke(app, ["--json", "show", "ab12cd34"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["verification_id"] == "ab12cd34"
    assert payload["audit"]["debate_pro"]["argument"] == "pro arg"


def test_show_404_is_friendly(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(
        monkeypatch,
        FakeClient(verifications=_FakeVerifications(error=LenzAuthError(message="not found", status_code=404))),
    )
    result = runner.invoke(app, ["--json", "show", "435100acc5464911"])
    assert result.exit_code == 1
    err = json.loads(result.stdout)["error"]
    assert err["code"] == "not_found"
    assert "verification_id" in err["message"]
    assert "lenz status <task_id>" in err["message"]


@pytest.mark.parametrize(
    ("status", "state_text"),
    [("processing", "still running"), ("needs_input", "waiting for input")],
)
def test_show_on_a_task_id_with_no_result_points_at_lenz_status(monkeypatch, status, state_text):
    from lenz_io.errors import LenzVerificationNotReadyError

    task_id = "a" * 32
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(
        monkeypatch,
        FakeClient(
            verifications=_FakeVerifications(
                error=LenzVerificationNotReadyError(
                    message="This check is still running.",
                    status_code=409,
                    code="verification_not_ready",
                    status=status,
                    task_id=task_id,
                    hint=f"Poll GET /verify/status/{task_id} until it completes, then read its result.",
                )
            )
        ),
    )
    result = runner.invoke(app, ["--json", "show", task_id])
    assert result.exit_code == 1
    err = json.loads(result.stdout)["error"]
    assert err["code"] == "not_ready"
    assert err["status"] == 409
    assert state_text in err["message"]
    # The command-line next step, not the raw HTTP endpoint the server names.
    assert err["fix"] == f"Run: lenz status {task_id}"


# ── login (was zero coverage) ────────────────────────────────────────────────
def test_login_saves_flag_key(monkeypatch):
    result = runner.invoke(app, ["--api-key", "lenz_flagkey", "login"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["status"] == "ok"  # non-tty → json contract
    assert cfg.resolve_api_key(None) == ("lenz_flagkey", "file")


def test_login_json_no_key_points_to_dashboard():
    result = runner.invoke(app, ["--json", "login"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["status"] == "no_key"
    assert "api-credentials" in payload["dashboard"]


def test_login_write_failure_is_friendly(monkeypatch):
    from lenz_io.cli import commands

    def _boom(key):
        raise OSError("disk full")

    monkeypatch.setattr(commands, "save_api_key", _boom)
    result = runner.invoke(app, ["--json", "--api-key", "lenz_k", "login"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"]["code"] == "write_failed"


# ── verify lifecycle branches ────────────────────────────────────────────────
def test_verify_detach_emits_task_id(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(monkeypatch, FakeClient())
    result = runner.invoke(app, ["--json", "verify", "claim", "--detach"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["status"] == "submitted"
    assert payload["task_id"] == "t-1"


def test_verify_claim_index_out_of_range(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(
        monkeypatch,
        FakeClient(
            statuses=[
                TaskStatus(
                    status="needs_input",
                    reason="multi_claim",
                    claims=[CandidateClaim(text="A"), CandidateClaim(text="B")],
                )
            ]
        ),
    )
    result = runner.invoke(app, ["--json", "verify", "blob", "--claim", "9"])
    assert result.exit_code == 2
    assert json.loads(result.stdout)["error"]["code"] == "invalid_selection"


@pytest.mark.parametrize("reason", ["clarification_required", "duplicate_found", "some_future_reason"])
def test_verify_unknown_needs_input_reason_fails_loudly(monkeypatch, reason):
    """A pause this release cannot resolve — a retired reason from an older
    server, or one added later — ends in an error that names it, never a
    picker or a hang."""
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(
        monkeypatch,
        FakeClient(statuses=[TaskStatus(status="needs_input", reason=reason)]),
    )
    result = runner.invoke(app, ["--json", "verify", "blob"])
    assert result.exit_code != 0
    error = json.loads(result.stdout)["error"]
    assert error["code"] == "needs_input"
    assert reason in error["message"]


def test_verify_timeout_emits_resume_fix(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(monkeypatch, FakeClient(statuses=[TaskStatus(status="processing")] * 3))
    result = runner.invoke(app, ["--json", "verify", "claim", "--timeout", "0"])
    assert result.exit_code == 1
    err = json.loads(result.stdout)["error"]
    assert err["code"] == "timeout"
    assert "--resume" in err["fix"]


def test_verify_ctrl_c_prints_resume_handle(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = FakeClient()

    def _interrupt(task_id):
        raise KeyboardInterrupt

    fake.get_status = _interrupt
    _patch_client(monkeypatch, fake)
    result = runner.invoke(app, ["--json", "verify", "claim"])
    assert result.exit_code == 130
    payload = json.loads(result.stdout)
    assert payload["status"] == "interrupted"
    assert payload["task_id"] == "t-1"


def test_parse_claim_selection():
    from lenz_io.cli.verify import _parse_claim_selection as p

    assert p(None) is None
    assert p("all") == "all"
    assert p("2") == [1]
    assert p("1, 2, 4, 5") == [0, 1, 3, 4]
    assert p("1,1,2") == [0, 1]  # dedup


def test_verify_multi_select_json_emits_array(monkeypatch):
    """`--claim 1,3` selects two claims → two pipelines → a JSON array of both
    verdicts (the new batch path)."""
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = _patch_client(
        monkeypatch,
        FakeClient(
            statuses=[
                TaskStatus(
                    status="needs_input",
                    reason="multi_claim",
                    claims=[CandidateClaim(text="A"), CandidateClaim(text="B"), CandidateClaim(text="C")],
                ),
                TaskStatus(status="completed", result=_verification()),  # for sel-1
                TaskStatus(status="completed", result=_verification()),  # for sel-2
            ]
        ),
    )
    result = runner.invoke(app, ["--json", "verify", "blob", "--claim", "1,3"])
    assert result.exit_code == 0
    assert fake.select_calls == [("t-1", ["A", "C"])]  # picked options 1 and 3
    payload = json.loads(result.stdout)
    assert isinstance(payload, list) and len(payload) == 2
    assert all(item["status"] == "completed" for item in payload)


def test_verify_select_all(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = _patch_client(
        monkeypatch,
        FakeClient(
            statuses=[
                TaskStatus(
                    status="needs_input",
                    reason="multi_claim",
                    claims=[CandidateClaim(text="A"), CandidateClaim(text="B")],
                ),
                TaskStatus(status="completed", result=_verification()),
                TaskStatus(status="completed", result=_verification()),
            ]
        ),
    )
    result = runner.invoke(app, ["--json", "verify", "blob", "--claim", "all"])
    assert result.exit_code == 0
    assert fake.select_calls == [("t-1", ["A", "B"])]
    assert len(json.loads(result.stdout)) == 2


def test_verify_multi_select_detach(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(
        monkeypatch,
        FakeClient(
            statuses=[
                TaskStatus(
                    status="needs_input",
                    reason="multi_claim",
                    claims=[CandidateClaim(text="A"), CandidateClaim(text="B")],
                ),
            ]
        ),
    )
    result = runner.invoke(app, ["--json", "verify", "blob", "--claim", "1,2", "--detach"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert len(payload) == 2 and all(p["status"] == "submitted" for p in payload)


def test_verify_claim_out_of_range_multi(monkeypatch):
    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(
        monkeypatch,
        FakeClient(
            statuses=[
                TaskStatus(
                    status="needs_input",
                    reason="multi_claim",
                    claims=[CandidateClaim(text="A"), CandidateClaim(text="B")],
                ),
            ]
        ),
    )
    result = runner.invoke(app, ["--json", "verify", "blob", "--claim", "1,9"])
    assert result.exit_code == 2
    assert json.loads(result.stdout)["error"]["code"] == "invalid_selection"


def test_verify_deadline_resets_after_pick(monkeypatch):
    """Time spent at the picker must not be charged against the second pipeline
    run's timeout. A fake clock jumps past the original deadline during the pick;
    with the reset the second round still has a full budget."""
    monkeypatch.setenv("LENZ_API_KEY", "k")
    seq = iter([0.0, 1.0, 50.0, 51.0])  # start, round1 check, reset, round2 check
    monkeypatch.setattr(verify_mod.time, "monotonic", lambda: next(seq, 100.0))
    _patch_client(
        monkeypatch,
        FakeClient(
            statuses=[
                TaskStatus(
                    status="needs_input",
                    reason="multi_claim",
                    claims=[CandidateClaim(text="A"), CandidateClaim(text="B")],
                ),
                TaskStatus(status="completed", result=_verification()),
            ]
        ),
    )
    result = runner.invoke(app, ["--json", "verify", "blob", "--claim", "1", "--timeout", "10"])
    assert result.exit_code == 0  # no spurious timeout despite the clock jump
    assert json.loads(result.stdout)["verdict"] == "False"


def test_resume_honors_claim_preselect(monkeypatch):
    """`--resume <id> --claim N` must auto-select on a resumed task that re-enters
    needs_input, not drop the preselection (regression: _resume ignored --claim)."""
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = _patch_client(
        monkeypatch,
        FakeClient(
            statuses=[
                TaskStatus(status="processing"),  # consumed by _resume's first poll
                TaskStatus(
                    status="needs_input",
                    reason="multi_claim",
                    claims=[CandidateClaim(text="claim A"), CandidateClaim(text="claim B")],
                ),
                TaskStatus(status="completed", result=_verification()),
            ]
        ),
    )
    result = runner.invoke(app, ["--json", "verify", "--resume", "t-1", "--claim", "2"])
    assert result.exit_code == 0  # not exit 3 (needs_input emitted)
    assert fake.select_calls == [("t-1", ["claim B"])]
    assert json.loads(result.stdout)["verdict"] == "False"


# ── quota errors ────────────────────────────────────────────────────────────
class TestQuotaErrorMapping:
    """The CLI's out-of-credits contract.

    Before the API moved quota from 403 to 402, an out-of-credits run was a
    LenzAuthError, so `--json` reported `"unauthorized"` and the human path
    told the user to re-authenticate a key that worked fine. `"no_credits"`
    was unreachable.
    """

    def _quota_error(self, **kwargs):
        from lenz_io.errors import map_response_to_error

        body = json.dumps(
            {
                "detail": "No remaining claim checks.",
                "code": "no_credits",
                "upgrade_url": "https://lenz.io/plans",
                "remaining": 0,
                **kwargs,
            }
        )
        return map_response_to_error(402, body, {})

    def test_json_payload_reports_no_credits_not_unauthorized(self):
        from lenz_io.cli.errors import to_payload

        err = to_payload(self._quota_error())["error"]
        assert err["code"] == "no_credits"
        assert err["status"] == 402
        assert err["upgrade_url"] == "https://lenz.io/plans"

    def test_friendly_text_does_not_tell_a_paying_user_to_re_login(self):
        from lenz_io.cli.errors import friendly_text

        text = friendly_text(self._quota_error())
        assert "lenz login" not in text
        assert "lenz.io/plans" in text

    def test_auth_errors_still_point_at_login(self):
        from lenz_io.cli.errors import friendly_text
        from lenz_io.errors import LenzAuthError

        assert "lenz login" in friendly_text(LenzAuthError(message="Unauthorized"))


# ── lazy-import guard ───────────────────────────────────────────────────────
def test_lazy_import_guard(monkeypatch, capsys):
    import importlib

    def _raise(name):
        raise ModuleNotFoundError(name="typer")

    monkeypatch.setattr(importlib, "import_module", _raise)
    with pytest.raises(SystemExit) as exc:
        lenz_io.cli.main()
    assert exc.value.code == 1
    assert "lenz-io[cli]" in capsys.readouterr().err


# ── non-UTF-8 locales ───────────────────────────────────────────────────────
# Python takes the standard streams' encoding from the ambient locale, so a
# C/POSIX environment hands the CLI ascii streams. Claim text is not ascii
# (en dashes, arrows, Greek letters, every non-English language), so without
# the entry point forcing UTF-8 the CLI dies on valid work — and `execute`'s
# catch-all reports the encode failure as though the *input* were at fault.
class _FakeStream:
    def __init__(self, *, raises: type[Exception] | None = None) -> None:
        self.calls: list[dict] = []
        self._raises = raises

    def reconfigure(self, **kwargs):
        if self._raises is not None:
            raise self._raises("nope")
        self.calls.append(kwargs)


def test_force_utf8_streams_encodes_leniently_but_decodes_strictly(monkeypatch):
    # Output gets `errors="replace"` so an unrepresentable character can't kill
    # a finished command. Input deliberately does NOT: a document that isn't
    # UTF-8 must fail loudly and for free, rather than decode to U+FFFD and be
    # submitted — and charged — as a claim the user never wrote.
    import sys

    streams = {name: _FakeStream() for name in ("stdin", "stdout", "stderr")}
    for name, stream in streams.items():
        monkeypatch.setattr(sys, name, stream)
    cli_pkg.force_utf8_streams()
    assert streams["stdin"].calls == [{"encoding": "utf-8"}]  # → errors defaults to strict
    for name in ("stdout", "stderr"):
        assert streams[name].calls == [{"encoding": "utf-8", "errors": "replace"}]


@pytest.mark.parametrize("boom", [ValueError, OSError, TypeError, RuntimeError])
def test_force_utf8_streams_survives_odd_streams(monkeypatch, boom):
    # A stream already replaced (pytest capture, a wrapper) has no
    # `reconfigure`; a detached one raises ValueError/OSError; a wrapper with a
    # narrower signature raises TypeError on `errors=`. This runs as the first
    # statement of `main()`, so none of them may take the CLI down before it has
    # run a single command.
    import io
    import sys
    import types

    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr(sys, "stdout", _FakeStream(raises=boom))
    monkeypatch.setattr(sys, "stderr", types.SimpleNamespace())  # no reconfigure at all
    cli_pkg.force_utf8_streams()  # no raise


def test_a_non_utf8_document_on_stdin_fails_before_anything_is_spent():
    """The other half of the strict-stdin decision, end to end.

    latin-1 bytes on stdin must not become a U+FFFD claim: the command exits
    nonzero with a decode error, having made no API call. ``base_url`` points
    at a dead port so a regression here fails offline (connection refused)
    instead of shipping a corrupted claim to the real API.
    """
    import os
    import subprocess
    import sys

    code = "import sys; sys.argv = ['lenz', 'extract', '-']; from lenz_io.cli import main; main()"
    proc = subprocess.run(
        [sys.executable, "-c", code],
        input=b"Caf\xe9 was founded in 1901",
        capture_output=True,
        env={
            **os.environ,
            "PYTHONIOENCODING": "ascii",
            "LENZ_API_KEY": "k",
            "LENZ_BASE_URL": "http://127.0.0.1:1",
        },
    )
    assert proc.returncode != 0
    assert b"can't decode" in proc.stdout + proc.stderr
    assert "\ufffd".encode() not in proc.stdout


def test_cli_renders_non_ascii_under_an_ascii_locale():
    """End-to-end, in a child process — the only way to get real ascii streams.

    `--help` is enough: the help text itself carries an em dash, so this fails
    (a Rich traceback, exit 1) on the pre-fix entry point without any network,
    key, or API call.
    """
    import os
    import subprocess
    import sys

    code = "import sys; sys.argv = ['lenz', '--help']; from lenz_io.cli import main; main()"
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "ascii"},
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert "Lenz — check facts and citations" in proc.stdout.decode("utf-8")
    assert b"Traceback" not in proc.stderr


# ── batch verify: N claims, N independent pipelines ──────────────────────────
# `lenz verify` fans out to a batch whenever a multi-claim input resolves to
# more than one pick (or `--detach` is set). Each row polls, renders and fails
# on its own; these tests pin the row-level contracts — the JSON shape per row,
# what the live table cell says, the compact final block, and the Ctrl-C
# detach promise ("these keep running, here's how to re-attach").


def _batch_client(script):
    """A client answering ``get_status`` per task_id from ``script``.

    ``script`` is ``{task_id: [status, ...]}``; the last entry repeats. Keyed
    by task rather than a shared FIFO because ``_poll_all`` iterates a *set* of
    pending ids — a positional queue would make these tests depend on set
    ordering, which Python randomises per run.
    """
    fake = FakeClient()

    def get_status(tid):
        fake.status_calls.append(tid)
        queue = script[tid]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    fake.get_status = get_status
    return fake


# ── _batch_item_json: one row of the --json array ───────────────────────────
def test_batch_item_json_never_polled_reads_as_timeout():
    from lenz_io.cli.verify import _batch_item_json

    assert _batch_item_json("t-9", "a claim", None) == {
        "task_id": "t-9",
        "claim": "a claim",
        "status": "timeout",
    }


def test_batch_item_json_completed_embeds_the_whole_verification():
    from lenz_io.cli.verify import _batch_item_json

    row = _batch_item_json("t-1", "a claim", TaskStatus(status="completed", result=_verification()))
    assert row["status"] == "completed"
    assert row["claim"] == "a claim"
    # the full verification, JSON-safe (not a repr of the pydantic model)
    assert row["verification"]["verdict"] == "False"
    assert row["verification"]["verification_id"] == "v-1"


def test_batch_item_json_failed_falls_back_from_error_to_failure_detail():
    from lenz_io.cli.verify import _batch_item_json

    row = _batch_item_json("t-1", "c", TaskStatus(status="failed", error="boom"))
    assert row["status"] == "failed" and row["error"] == "boom"

    # `error` empty → the server's failure_detail is the message, not None
    row = _batch_item_json("t-1", "c", TaskStatus(status="failed", failure_detail="all providers down"))
    assert row["error"] == "all providers down"


def test_batch_item_json_completed_without_a_result_carries_no_verification_key():
    """A `completed` status that somehow arrives with no result must not produce
    a half-built row — it falls through to the plain status echo, so consumers
    that see `status == "completed"` still have to check for `verification`."""
    from lenz_io.cli.verify import _batch_item_json

    row = _batch_item_json("t-1", "c", TaskStatus(status="completed", result=None))
    assert row["status"] == "completed"
    assert "verification" not in row


def test_batch_item_json_echoes_a_non_terminal_status_and_defaults_to_unknown():
    from lenz_io.cli.verify import _batch_item_json

    assert _batch_item_json("t", "c", TaskStatus(status="processing"))["status"] == "processing"
    assert _batch_item_json("t", "c", TaskStatus(status=""))["status"] == "unknown"


# ── _batch_status_cell / _truncate / render_batch_table: the live table ──────
def test_batch_status_cell_pending_row_spins_with_a_generic_label():
    from rich.spinner import Spinner

    from lenz_io.cli.render import _batch_status_cell

    cell = _batch_status_cell(None)
    assert isinstance(cell, Spinner)
    assert "Verifying" in cell.text.plain


def test_batch_status_cell_processing_row_spins_with_the_friendly_step():
    """The cell shows the step name only — the "Verifying… " prefix that the
    single-claim spinner carries would repeat on every row of the table."""
    from rich.spinner import Spinner

    from lenz_io.cli.render import _batch_status_cell

    cell = _batch_status_cell(TaskStatus(status="processing", progress={"step": "research"}))
    assert isinstance(cell, Spinner)
    assert cell.text.plain == "Gathering evidence"

    # an unmapped step still renders, cleaned up rather than raw
    cell = _batch_status_cell(TaskStatus(status="processing", progress={"step": "some_new_step"}))
    assert cell.text.plain == "Some new step"


def test_batch_status_cell_completed_shows_verdict_confidence_score_and_color():
    from lenz_io.cli.render import _batch_status_cell

    cell = _batch_status_cell(TaskStatus(status="completed", result=_verification()))
    assert cell.plain == "False (high) 1/10"
    assert cell.style == "bold red"  # the verdict colour is the at-a-glance signal

    mixed = _verification().model_copy(update={"verdict": "Mixed", "lenz_score": 5})
    assert _batch_status_cell(TaskStatus(status="completed", result=mixed)).style == "bold yellow"


def test_batch_status_cell_completed_without_a_score_omits_it():
    from lenz_io.cli.render import _batch_status_cell

    v = _verification().model_copy(update={"lenz_score": None})
    assert _batch_status_cell(TaskStatus(status="completed", result=v)).plain == "False (high)"


def test_batch_status_cell_failed_and_other_states_are_plain_text():
    from lenz_io.cli.render import _batch_status_cell

    failed = _batch_status_cell(TaskStatus(status="failed"))
    assert failed.plain == "failed" and failed.style == "red"
    # anything else (e.g. a needs_input we can't service mid-batch) echoes
    assert _batch_status_cell(TaskStatus(status="needs_input")).plain == "needs_input"


def test_truncate_collapses_whitespace_and_never_exceeds_the_width():
    from lenz_io.cli.render import _truncate

    assert _truncate("a  b\n\tc") == "a b c"  # a pasted paragraph must stay one row
    assert _truncate("short", 60) == "short"
    clipped = _truncate("x" * 100, 10)
    assert clipped == "x" * 9 + "…"
    assert len(clipped) == 10  # the column width is a hard cap, ellipsis included
    assert _truncate("", 10) == ""


def test_render_batch_table_is_one_row_per_claim_with_a_position_marker():
    from lenz_io.cli.render import render_batch_table

    picks = [("t-1", "the first claim"), ("t-2", "second claim " * 20)]
    table = render_batch_table(picks, {"t-1": TaskStatus(status="completed", result=_verification())})
    assert table.row_count == 2

    text = _render_renderable(table)
    assert "[1/2]" in text and "[2/2]" in text
    assert "the first claim" in text
    assert "False (high) 1/10" in text  # the resolved row shows its verdict
    assert "…" in text  # the long claim is truncated, not wrapped across rows


def test_render_batch_table_tolerates_a_task_with_no_status_yet():
    """Rows are keyed by task_id off a dict that starts empty — a missing key
    must render the pending spinner, not raise."""
    from lenz_io.cli.render import render_batch_table

    text = _render_renderable(render_batch_table([("t-1", "a claim")], {}))
    assert "a claim" in text


# ── render_batch_details / _batch_verdict_block: the final verdicts ──────────
def _details(picks, statuses):
    from lenz_io.cli.render import render_batch_details

    return _render(render_batch_details, picks, statuses)


def test_render_batch_details_completed_row_is_deliberately_compact():
    text = _details([("t-1", "the claim")], {"t-1": TaskStatus(status="completed", result=_verification())})
    assert "[1/1] the claim" in text
    assert "False" in text and "(high)" in text and "score 1/10" in text
    assert "Nope." in text  # executive_summary when there's no key_finding
    assert "2 sources" in text
    assert "verification_id: v-1" in text
    # the compact block omits what single-claim verify shows — in a batch of N
    # the source list and the ask hint repeat into a wall
    assert "https://a.test" not in text
    assert "lenz ask" not in text


def test_render_batch_details_prefers_the_key_finding_over_the_summary():
    v = _verification().model_copy(update={"key_finding": "Sharks do get cancer."})
    text = _details([("t-1", "c")], {"t-1": TaskStatus(status="completed", result=v)})
    assert "Sharks do get cancer." in text
    assert "Nope." not in text  # only one of the two, never both


def test_render_batch_details_singularizes_a_lone_source():
    v = _verification().model_copy(update={"sources": [Source(title="A", url="https://a.test")]})
    text = _details([("t-1", "c")], {"t-1": TaskStatus(status="completed", result=v)})
    assert "1 source" in text and "1 sources" not in text


def test_render_batch_details_omits_the_footer_when_there_is_nothing_in_it():
    v = _verification().model_copy(update={"sources": [], "verification_id": ""})
    text = _details([("t-1", "c")], {"t-1": TaskStatus(status="completed", result=v)})
    assert "source" not in text and "verification_id" not in text


def test_render_batch_details_failed_row_shows_the_reason():
    text = _details([("t-1", "c")], {"t-1": TaskStatus(status="failed", error="pipeline exploded")})
    assert "Failed:" in text and "pipeline exploded" in text

    text = _details([("t-1", "c")], {"t-1": TaskStatus(status="failed", failure_detail="upstream gone")})
    assert "upstream gone" in text

    # neither field set → a generic reason, never an empty "Failed:" line
    text = _details([("t-1", "c")], {"t-1": TaskStatus(status="failed")})
    assert "pipeline error" in text


def test_render_batch_details_unfinished_rows_offer_a_resume_command():
    """A row that never resolved is the one place the batch must hand back a
    handle — the work is still running server-side and is already paid for."""
    text = _details([("t-1", "c")], {"t-1": None})
    assert "timed out" in text
    assert "lenz verify --resume t-1" in text

    text = _details([("t-1", "c")], {"t-1": TaskStatus(status="processing")})
    assert "processing" in text
    assert "lenz verify --resume t-1" in text


def test_render_batch_details_separates_rows_but_does_not_lead_with_a_rule():
    st = TaskStatus(status="completed", result=_verification())
    text = _details([("t-1", "first"), ("t-2", "second")], {"t-1": st, "t-2": st})
    assert "[1/2] first" in text and "[2/2] second" in text
    assert "─" in text
    assert text.index("[1/2]") < text.index("─") < text.index("[2/2]")


# ── _emit_detached_batch: --detach over N claims ─────────────────────────────
def test_emit_detached_batch_pretty_prints_a_resume_command_per_claim():
    from lenz_io.cli.verify import _emit_detached_batch

    text = _render(_emit_detached_batch, [("t-1", "claim A"), ("t-2", "claim B")])
    assert "Started 2 verification(s):" in text
    assert "claim A" in text and "claim B" in text
    assert "lenz verify --resume t-1" in text
    assert "lenz verify --resume t-2" in text


def test_resume_hint_pretty_prints_the_reattach_command():
    """The single-claim Ctrl-C promise. Its --json half is covered by
    test_verify_ctrl_c_prints_resume_handle; this is the human half."""
    text = _render(lambda out, tid: out.resume_hint(tid), "t-7")
    assert "Still running server-side." in text
    assert "lenz verify --resume t-7" in text


# ── _poll_all: N tasks polled to terminal, or detached ───────────────────────
def test_poll_all_stops_polling_a_task_once_it_resolves():
    from lenz_io.cli.verify import _poll_all

    out, _ = _pretty_output()
    picks = [("t-1", "A"), ("t-2", "B")]
    fake = _batch_client(
        {
            "t-1": [TaskStatus(status="completed", result=_verification())],
            "t-2": [TaskStatus(status="processing"), TaskStatus(status="failed", error="boom")],
        }
    )
    statuses = {"t-1": None, "t-2": None}

    _poll_all(fake, out, picks, 30.0, statuses, on_update=None)

    # t-1 resolved on the first round and is never polled again; t-2 needed two
    assert fake.status_calls.count("t-1") == 1
    assert fake.status_calls.count("t-2") == 2
    assert statuses["t-1"].status == "completed"
    assert statuses["t-2"].status == "failed"


def test_poll_all_refreshes_the_live_table_once_per_round():
    """``on_update`` is how the Live table redraws. It must fire per round, not
    per task — otherwise the table repaints N times a round for no reason."""
    from lenz_io.cli.verify import _poll_all

    out, _ = _pretty_output()
    ticks = []
    fake = _batch_client(
        {
            "t-1": [TaskStatus(status="completed", result=_verification())],
            "t-2": [TaskStatus(status="processing"), TaskStatus(status="completed", result=_verification())],
        }
    )
    _poll_all(
        fake,
        out,
        [("t-1", "A"), ("t-2", "B")],
        30.0,
        {"t-1": None, "t-2": None},
        on_update=lambda: ticks.append(1),
    )
    assert len(ticks) == 2


def test_poll_all_past_its_deadline_polls_nothing_and_every_row_reads_as_timeout(monkeypatch):
    from lenz_io.cli.verify import _batch_item_json, _poll_all

    seq = iter([0.0, 99.0])  # deadline computed, then the first while-check is already past it
    monkeypatch.setattr(verify_mod.time, "monotonic", lambda: next(seq, 999.0))
    out, _ = _pretty_output()
    fake = _batch_client({"t-1": [TaskStatus(status="processing")], "t-2": [TaskStatus(status="processing")]})
    statuses = {"t-1": None, "t-2": None}

    _poll_all(fake, out, [("t-1", "A"), ("t-2", "B")], 10.0, statuses, on_update=None)

    assert fake.status_calls == []
    assert statuses == {"t-1": None, "t-2": None}
    assert _batch_item_json("t-1", "A", statuses["t-1"])["status"] == "timeout"


def test_poll_all_keeps_the_last_seen_status_of_a_task_that_outruns_the_deadline(monkeypatch):
    """A task polled at least once ends at its last-seen status (`processing`),
    NOT None — only a never-polled task reads as `timeout`. Either way the row
    is non-terminal, so render_batch_details offers a resume command."""
    from lenz_io.cli.verify import _batch_item_json, _poll_all

    seq = iter([0.0, 1.0, 99.0])  # deadline, round-1 check, round-2 check is past it
    monkeypatch.setattr(verify_mod.time, "monotonic", lambda: next(seq, 999.0))
    out, _ = _pretty_output()
    fake = _batch_client({"t-1": [TaskStatus(status="processing")]})
    statuses = {"t-1": None}

    _poll_all(fake, out, [("t-1", "A")], 10.0, statuses, on_update=None)

    assert fake.status_calls == ["t-1"]
    assert statuses["t-1"].status == "processing"
    assert _batch_item_json("t-1", "A", statuses["t-1"])["status"] == "processing"


def test_poll_all_ctrl_c_detaches_only_the_tasks_still_running():
    """Ctrl-C mid-batch exits 130 and prints a re-attach line for each task that
    is still running — and none for one that already finished, where a resume
    would just be a confusing extra round-trip."""
    from lenz_io.cli.verify import _poll_all

    out, buf = _pretty_output()
    picks = [("t-1", "A"), ("t-2", "B"), ("t-3", "C")]
    fake = FakeClient()
    done = TaskStatus(status="completed", result=_verification())

    def get_status(tid):
        fake.status_calls.append(tid)
        # Interrupt only once every task has been polled once, so t-1 is out of
        # `pending` no matter which order the set iterates in.
        if len(fake.status_calls) > len(picks):
            raise KeyboardInterrupt
        return done if tid == "t-1" else TaskStatus(status="processing")

    fake.get_status = get_status

    with pytest.raises(SystemExit) as exc:
        _poll_all(fake, out, picks, 30.0, {t: None for t, _ in picks}, on_update=None)

    assert exc.value.code == 130
    text = buf.getvalue()
    assert "Detached — these keep running. Re-attach:" in text
    assert "lenz verify --resume t-1" not in text  # already completed
    assert "lenz verify --resume t-2" in text
    assert "lenz verify --resume t-3" in text
    # printed in the order the user picked them, not the poll set's order
    assert text.index("t-2") < text.index("t-3")


def test_verify_batch_ctrl_c_exits_130(monkeypatch):
    """The same detach contract end-to-end through the CLI: a multi-claim pick
    fans out to a batch, Ctrl-C during the batch poll exits 130 (not 1, and not
    a traceback)."""
    monkeypatch.setenv("LENZ_API_KEY", "k")
    fake = FakeClient(
        statuses=[
            TaskStatus(
                status="needs_input",
                reason="multi_claim",
                claims=[CandidateClaim(text="A"), CandidateClaim(text="B")],
            )
        ]
    )
    real_get_status = fake.get_status

    def get_status(task_id):
        if fake.select_calls:  # past the picker → we're in the batch poll
            raise KeyboardInterrupt
        return real_get_status(task_id)

    fake.get_status = get_status
    _patch_client(monkeypatch, fake)

    result = runner.invoke(app, ["--json", "verify", "blob", "--claim", "all"])
    assert result.exit_code == 130


def test_a_removed_verification_reports_code_gone(monkeypatch):
    from lenz_io.errors import LenzGoneError

    monkeypatch.setenv("LENZ_API_KEY", "k")
    _patch_client(
        monkeypatch,
        FakeClient(
            verifications=_FakeVerifications(
                error=LenzGoneError(
                    message="This verification is no longer available.",
                    status_code=410,
                    code="purged",
                    purged_at="2026-09-25T10:00:00+00:00",
                )
            )
        ),
    )
    result = runner.invoke(app, ["--json", "show", "a1b2c3d4"])
    assert result.exit_code == 1
    err = json.loads(result.stdout)["error"]
    assert err["code"] == "gone"
    assert err["status"] == 410


def test_poll_all_marks_a_removed_task_failed_and_keeps_polling_the_rest():
    from lenz_io.cli.verify import _poll_all
    from lenz_io.errors import LenzGoneError

    out, _ = _pretty_output()
    picks = [("t-1", "A"), ("t-2", "B")]
    fake = FakeClient()
    calls = {"t-2": 0}

    def get_status(tid):
        fake.status_calls.append(tid)
        if tid == "t-1":
            raise LenzGoneError(message="This verification is no longer available.", status_code=410, code="purged")
        calls["t-2"] += 1
        return (
            TaskStatus(status="processing")
            if calls["t-2"] == 1
            else TaskStatus(status="completed", result=_verification())
        )

    fake.get_status = get_status
    statuses = {"t-1": None, "t-2": None}

    _poll_all(fake, out, picks, 30.0, statuses, on_update=None)

    assert fake.status_calls.count("t-1") == 1
    assert statuses["t-1"].status == "failed"
    assert "no longer available" in statuses["t-1"].error
    assert statuses["t-2"].status == "completed"


# ── polling honours the server's poll_after_seconds ─────────────────────────
def _status(tid, status, hint=None):
    from lenz_io.models import Progress

    return TaskStatus(task_id=tid, status=status, progress=Progress(poll_after_seconds=hint))


def test_next_wait_takes_the_servers_hint_else_the_fallback():
    assert verify_mod._next_wait([_status("a", "processing", 7)]) == 7.0
    assert verify_mod._next_wait([_status("a", "processing", None)]) == verify_mod.POLL_INTERVAL
    # Out of the client's bounds (1-30 s): ignored, like *_and_wait does.
    assert verify_mod._next_wait([_status("a", "processing", 300)]) == verify_mod.POLL_INTERVAL
    # A batch waits the shortest hint among what is still pending.
    assert verify_mod._next_wait([_status("a", "processing", 9), _status("b", "processing", 4), None]) == 4.0


def test_the_batch_poll_sleeps_the_hint(monkeypatch):
    from lenz_io.cli.render import Output

    slept = []
    monkeypatch.setattr(verify_mod.time, "sleep", lambda s: slept.append(s))
    fake = _batch_client({"t1": [_status("t1", "processing", 6), _status("t1", "completed")]})
    statuses = {}
    out = Output(json_mode=False, no_color=True)
    verify_mod._poll_all(fake, out, [("t1", "A claim.")], 60.0, statuses, on_update=None)
    assert slept == [6.0]
    assert statuses["t1"].status == "completed"


def test_verify_timeout_defaults_to_300s():
    import inspect

    from lenz_io.cli.verify import verify

    assert inspect.signature(verify).parameters["timeout"].default.default == 300.0
