"""Tests for supplied_sources across models, core payload serialization,
client and async client methods, and CLI --source-file parsing.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import respx
from typer.testing import CliRunner

from lenz_io import (
    AsyncLenz,
    Lenz,
    SuppliedSource,
    TraceSource,
)
from lenz_io._core import _check_payload, _review_payload
from lenz_io.cli import _run, config as cfg
from lenz_io.cli._run import parse_source_file_arg, parse_source_file_args
from lenz_io.cli.app import app
from lenz_io.cli.errors import CLIError
from lenz_io.errors import LenzUsageError

runner = CliRunner()


# ── Model & Type Tests ────────────────────────────────────────────────────────


def test_supplied_source_dict_structure() -> None:
    source: SuppliedSource = {
        "text": "The boiling point of water is 100 degrees Celsius at 1 atm.",
        "url": "https://example.com/water",
        "doi": "10.1000/182",
        "cite": "Water Handbook",
        "title": "Water Properties",
        "published_date": "2024-01-01",
    }
    assert source["text"].startswith("The boiling point")
    assert source["title"] == "Water Properties"


def test_trace_source_origin_defaults_and_preserves_supplied() -> None:
    src = TraceSource(url="https://example.com")
    assert src.origin == "web"
    src_none = TraceSource.model_validate({"url": "https://example.com", "origin": None})
    assert src_none.origin == "web"
    src_empty = TraceSource.model_validate({"url": "https://example.com", "origin": ""})
    assert src_empty.origin == "web"
    src_sup = TraceSource.model_validate({"url": "https://example.com", "origin": "supplied"})
    assert src_sup.origin == "supplied"


# ── Payload Serialization Tests ───────────────────────────────────────────────


def test_review_payload_serialization() -> None:
    sources = [{"text": "Ref text", "title": "Manual"}]
    payload = _review_payload(
        text="Draft content",
        max_checks=10,
        verifiers=["fact", "citation"],
        suggest_edits=True,
        language="",
        webhook_url=None,
        visibility="private",
        supplied_sources=sources,
    )
    assert payload["text"] == "Draft content"
    assert payload["supplied_sources"] == sources
    assert payload["max_checks"] == 10
    assert payload["verifiers"] == ["fact", "citation"]
    assert payload["suggest_edits"] is True


def test_check_payload_serialization() -> None:
    sources = [{"text": "Context", "title": "Paper"}]
    payload = _check_payload(
        statement="Water boils at 100 C.",
        items=None,
        verifier="fact",
        supplied_sources=sources,
    )
    assert payload["verifier"] == "fact"
    assert payload["supplied_sources"] == sources
    assert payload["items"] == [{"statement": "Water boils at 100 C."}]


def test_invalid_supplied_sources_raises_usage_error() -> None:
    with pytest.raises(LenzUsageError) as exc_info:
        _review_payload(
            text="Draft",
            supplied_sources=["not a dict"],  # type: ignore[list-item]
        )
    assert exc_info.value.code == "invalid_argument"
    assert exc_info.value.param == "supplied_sources[0]"

    with pytest.raises(LenzUsageError) as chk_exc:
        _check_payload(
            statement="Claim",
            items=None,
            verifier="fact",
            supplied_sources=[123],  # type: ignore[list-item]
        )
    assert chk_exc.value.code == "invalid_argument"
    assert chk_exc.value.param == "supplied_sources[0]"


# ── Client Network Wiring Tests ───────────────────────────────────────────────


def test_sync_client_methods_forward_supplied_sources() -> None:
    sources = [{"text": "Source text", "title": "Doc"}]
    client = Lenz(api_key="lenz_test_key")

    with respx.mock(assert_all_called=True) as router:
        r_route = router.post("https://lenz.io/api/v1/review").respond(
            202, json={"review_id": "r-1", "status": "queued"}
        )
        c_route = router.post("https://lenz.io/api/v1/check").respond(
            200, json={"check_id": "chk-1", "status": "completed", "verifier": "fact", "findings": []}
        )

        client.review(text="Test draft", supplied_sources=sources)
        assert json.loads(r_route.calls.last.request.content)["supplied_sources"] == sources

        client.check(statement="Test statement", supplied_sources=sources)
        assert json.loads(c_route.calls.last.request.content)["supplied_sources"] == sources


@pytest.mark.asyncio
async def test_async_client_methods_forward_supplied_sources() -> None:
    sources = [{"text": "Source text", "title": "Doc"}]
    async with AsyncLenz(api_key="lenz_test_key") as client:
        with respx.mock(assert_all_called=True) as router:
            r_route = router.post("https://lenz.io/api/v1/review").respond(
                202, json={"review_id": "r-1", "status": "queued"}
            )
            c_route = router.post("https://lenz.io/api/v1/check").respond(
                200, json={"check_id": "chk-1", "status": "completed", "verifier": "fact", "findings": []}
            )

            await client.review(text="Test draft", supplied_sources=sources)
            assert json.loads(r_route.calls.last.request.content)["supplied_sources"] == sources

            await client.check(statement="Test statement", supplied_sources=sources)
            assert json.loads(c_route.calls.last.request.content)["supplied_sources"] == sources


# ── CLI Source File Parsing Tests ─────────────────────────────────────────────


def test_parse_source_file_plain(tmp_path: Path) -> None:
    file = tmp_path / "article.txt"
    file.write_text("Detailed research content.", encoding="utf-8")

    parsed = parse_source_file_arg(str(file))
    assert parsed["text"] == "Detailed research content."
    assert parsed["title"] == "article.txt"
    assert "url" not in parsed
    assert "doi" not in parsed


def test_parse_source_file_bracket_metadata(tmp_path: Path) -> None:
    file = tmp_path / "paper.txt"
    file.write_text("Scientific study content.", encoding="utf-8")

    spec = f"[url=https://example.com/paper,title=Study A,doi=10.1234/567,date=2024-03-15]:{file}"
    parsed = parse_source_file_arg(spec)
    assert parsed["text"] == "Scientific study content."
    assert parsed["title"] == "Study A"
    assert parsed["url"] == "https://example.com/paper"
    assert parsed["doi"] == "10.1234/567"
    assert parsed["published_date"] == "2024-03-15"


def test_parse_source_file_bracket_trailing_colon(tmp_path: Path) -> None:
    file = tmp_path / "notes.txt"
    file.write_text("Field notes.", encoding="utf-8")

    spec = f"[title=Field Notes:]: {file}"
    parsed = parse_source_file_arg(spec)
    assert parsed["title"] == "Field Notes"
    assert parsed["text"] == "Field notes."


def test_parse_source_file_prefix_metadata(tmp_path: Path) -> None:
    file = tmp_path / "source.txt"
    file.write_text("Evidence text.", encoding="utf-8")

    spec = f"url=https://example.com/evidence:title=Evidence 1:cite=Smith 2024:{file}"
    parsed = parse_source_file_arg(spec)
    assert parsed["text"] == "Evidence text."
    assert parsed["title"] == "Evidence 1"
    assert parsed["url"] == "https://example.com/evidence"
    assert parsed["cite"] == "Smith 2024"


def test_parse_source_file_url_with_colons_and_query_params(tmp_path: Path) -> None:
    file = tmp_path / "source.txt"
    file.write_text("Evidence text.", encoding="utf-8")

    spec = f"[url=https://example.com/a:b?x=1,ref=2,title=Evidence 2]:{file}"
    parsed = parse_source_file_arg(spec)
    assert parsed["url"] == "https://example.com/a:b?x=1,ref=2"
    assert parsed["title"] == "Evidence 2"

    with pytest.raises(CLIError, match="Unknown source file metadata key 'author'"):
        parse_source_file_arg(f"author=Smith:{file}")


def test_parse_source_file_bracket_nested_brackets(tmp_path: Path) -> None:
    file = tmp_path / "case.txt"
    file.write_text("Judgment text.", encoding="utf-8")

    spec = f"[cite=[2024] UKSC 12,title= Judgment [Final]]:{file}"
    parsed = parse_source_file_arg(spec)
    assert parsed["text"] == "Judgment text."
    assert parsed["cite"] == "[2024] UKSC 12"
    assert parsed["title"] == "Judgment [Final]"


def test_parse_source_file_prefix_windows_drive_letter(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    win_file = tmp_path / r"C:\paper.txt"
    win_file.write_text("Windows path content.", encoding="utf-8")

    spec = r"title=Paper:C:\paper.txt"
    parsed = parse_source_file_arg(spec)
    assert parsed["text"] == "Windows path content."
    assert parsed["title"] == "Paper"


def test_parse_source_file_error_cases(tmp_path: Path) -> None:
    with pytest.raises(CLIError) as exc1:
        parse_source_file_arg("non_existent_file_12345.txt")
    assert exc1.value.code == "source_file_not_found" and exc1.value.exit_code == 2

    empty = tmp_path / "empty.txt"
    empty.write_text("   \n\t  ", encoding="utf-8")
    with pytest.raises(CLIError) as exc2:
        parse_source_file_arg(str(empty))
    assert exc2.value.code == "empty_source_file" and exc2.value.exit_code == 2

    with pytest.raises(CLIError) as exc3:
        parse_source_file_arg("   ")
    assert exc3.value.code == "invalid_source_file_arg" and exc3.value.exit_code == 2

    doc = tmp_path / "doc.txt"
    doc.write_text("Data", encoding="utf-8")
    with pytest.raises(CLIError) as exc4:
        parse_source_file_arg(f"[url=https://example.com:{doc}")
    assert exc4.value.code == "invalid_source_file_arg" and exc4.value.exit_code == 2

    with pytest.raises(CLIError) as exc5:
        parse_source_file_arg(f"[invalid_key=foo]:{doc}")
    assert exc5.value.code == "invalid_source_file_arg" and exc5.value.exit_code == 2


def test_parse_source_file_args_empty_or_none() -> None:
    assert parse_source_file_args(None) is None
    assert parse_source_file_args([]) is None


# ── CLI End-to-End Invocations ────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _cli_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("LENZ_BASE_URL", raising=False)
    monkeypatch.setenv("LENZ_API_KEY", "lenz_test_key")
    monkeypatch.setattr(cfg, "config_path", lambda: tmp_path / "config.json")
    monkeypatch.setattr("lenz_io.client.time.sleep", lambda s: None)


def test_cli_review_with_source_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    draft = tmp_path / "draft.txt"
    draft.write_text("Review draft text with factual claims.", encoding="utf-8")
    source = tmp_path / "source.txt"
    source.write_text("Verified source documentation.", encoding="utf-8")

    captured_kwargs: dict[str, Any] = {}

    class _MockClient:
        def review(self, text: str, **kwargs: Any) -> Any:
            captured_kwargs.update(kwargs)
            captured_kwargs["text"] = text
            from lenz_io.models import ReviewStarted

            return ReviewStarted(review_id="r-100", status="queued")

        def close(self) -> None:
            pass

    monkeypatch.setattr(_run, "build_client", lambda **kw: _MockClient())

    res = runner.invoke(
        app,
        ["review", str(draft), "--detach", "--source-file", f"title=Primary Source:{source}"],
    )
    assert res.exit_code == 0, res.output
    assert captured_kwargs["text"] == "Review draft text with factual claims."
    assert captured_kwargs["supplied_sources"] == [
        {"text": "Verified source documentation.", "title": "Primary Source"}
    ]


def test_cli_check_with_source_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    source = tmp_path / "ref.txt"
    source.write_text("Water boils at 100 C at 1 atm.", encoding="utf-8")

    captured_kwargs: dict[str, Any] = {}

    class _MockClient:
        def check_and_wait(self, statement: str | None = None, **kwargs: Any) -> Any:
            captured_kwargs.update(kwargs)
            captured_kwargs["statement"] = statement
            from lenz_io.models import Check

            return Check(check_id="chk_100", status="completed", verifier="fact", result="clean", findings=[])

        def close(self) -> None:
            pass

    monkeypatch.setattr(_run, "build_client", lambda **kw: _MockClient())

    res = runner.invoke(
        app,
        ["check", "Water boils at 100 C.", "--source-file", f"[title=Ref Doc,url=https://nist.gov]:{source}"],
    )
    assert res.exit_code == 0, res.output
    assert captured_kwargs["items"] == [{"statement": "Water boils at 100 C."}]
    assert captured_kwargs["supplied_sources"] == [
        {"text": "Water boils at 100 C at 1 atm.", "title": "Ref Doc", "url": "https://nist.gov"}
    ]
