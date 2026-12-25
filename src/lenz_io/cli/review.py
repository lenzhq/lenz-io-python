"""``lenz review`` — review a whole draft in one call: every claim gets a
fact check, and the issues come back with suggested rewrites.

Progress is shown by default on a terminal: verdicts print as soon as they
are in, and a row is rewritten when its finding is updated. The final
result goes to stdout; ``--json`` (or a non-terminal stdout) prints the review
body instead.

The exit code is the review's ``result``, so a CI step can gate on it and
never read an outage as a clean draft::

    0  clean          every selected check completed with no issue
    1  issues /       ``issues_found`` or ``needs_review`` — at least one
       needs review   finding needs attention before publishing
    2  anything else  ``incomplete``, ``unchecked``, failed, timed out, or an
                      error (a bad key, no checks left, a bad flag)

The draft's first 20 sources (its links and DOIs; in a file, keep links as
markdown links) are checked too, at 1 check per checked citation: their
count and their issues print after the claims. ``--max-citations N`` checks
the first N, and ``--max-citations 0`` none. ``--max-assessments 0`` checks
the sources and no claim. This default is the CLI's own: the SDK's
``review()`` checks no citation unless asked.

``--detach`` submits and prints the ``review_id``; ``lenz review --resume <id>``
picks it up again, as does Ctrl-C's hint.
"""

from __future__ import annotations

import re
import sys
import tempfile
from pathlib import Path
from typing import Any

import typer
from rich.markup import escape

from lenz_io import Lenz
from lenz_io._core import _is_bare_url
from lenz_io.errors import LenzError, ReviewFailed, ReviewTimeout
from lenz_io.models import Finding, ReviewContinueAccepted, ReviewFull, ReviewIssues, RunProgress

from ._run import execute, parse_source_file_args, read_text_arg
from .context import CLIState
from .errors import CLIError
from .render import _VERDICT_COLOR, Output, _truncate, render_run_warnings

_EXPORT_FORMATS = {".docx": "docx"}

#: What to do when the page behind a link could not be read (`page_unreadable`).
_PASTE_THE_TEXT = "Paste the page's text instead."

EXIT_CLEAN = 0
EXIT_ISSUES = 1
EXIT_OTHER = 2
_EXIT_BY_RESULT = {
    "clean": EXIT_CLEAN,
    "needs_review": EXIT_ISSUES,
    "issues_found": EXIT_ISSUES,
}

_URL = re.compile(r"^https?://\S+$", re.IGNORECASE)

_RESULT_LABEL = {
    "clean": "[green]clean[/green]",
    "needs_review": "[yellow]needs review[/yellow]",
    "issues_found": "[red]issues found[/red]",
    "incomplete": "[yellow]incomplete[/yellow]",
    "unchecked": "[yellow]unchecked[/yellow]",
}


def review(
    ctx: typer.Context,
    draft: str = typer.Argument(
        None,
        help=(
            "The draft: a file path (.docx, .pdf, .png, .jpg, .webp, .mp3, .m4a, "
            ".wav, .ogg, .webm, or text), '-' (or a pipe) for stdin, or one http(s) URL "
            "(web articles, Google Docs, YouTube videos, direct PDF URLs, direct image URLs, or direct audio URLs)."
        ),
    ),
    issues: bool = typer.Option(False, "--issues", help="Print only the issues (and any failed rows)."),
    max_checks: int | None = typer.Option(
        None,
        "--max-checks",
        metavar="N",
        min=0,
        help="Check at most N items across all verifiers (>= 1; checks all when omitted). 0 is deprecated.",
    ),
    verifiers: list[str] | None = typer.Option(  # noqa: B008
        None,
        "--verifier",
        metavar="VERIFIER",
        help="Run only this verifier: fact | citation | math | visual | logic | reference. Repeatable.",
    ),
    item_ids: list[str] | None = typer.Option(  # noqa: B008
        None,
        "--item-id",
        metavar="ITEM_ID",
        help="With --continue: run only this item (itm_...). Repeatable, up to 200; not with --verifier.",
    ),
    max_assessments: int = typer.Option(
        None,
        "--max-assessments",
        metavar="N",
        min=0,
        help="Assess at most N claims (>= 0; 0 = no claim, e.g. with --max-citations).",
    ),
    max_verifications: int = typer.Option(
        None,
        "--max-verifications",
        metavar="N",
        help="Verify at most N claims against sources (default 5; 0 = initial checks only).",
    ),
    depth: str | None = typer.Option(
        None,
        "--depth",
        metavar="LEVEL",
        hidden=True,
        help="Deprecated no-op retained for 4.x compatibility; has no effect.",
    ),
    max_citations: int = typer.Option(
        None,
        "--max-citations",
        metavar="N",
        min=0,
        max=20,
        help="Check the draft's first N sources (0-20, default 20; 0 = none). 1 check per checked citation.",
    ),
    language: str = typer.Option(
        None,
        "--language",
        metavar="CODE",
        help="Write the results in this language (ISO 639-1, e.g. de). Default English.",
    ),
    detach: bool = typer.Option(False, "--detach", help="Submit and exit; print the review_id to resume."),
    resume: str | None = typer.Option(None, "--resume", metavar="REVIEW_ID", help="Pick up a review started earlier."),
    run_id: str | None = typer.Option(
        None,
        "--run-id",
        metavar="RUN_ID",
        help="With --resume: wait for this continuation run, by its run_id.",
    ),
    continue_id: str | None = typer.Option(
        None,
        "--continue",
        metavar="REVIEW_ID",
        help="Check what a finished review left open, without resubmitting the draft.",
    ),
    timeout: float = typer.Option(600.0, "--timeout", help="Max seconds to wait."),
    source_file: list[str] | None = typer.Option(  # noqa: B008
        None,
        "--source-file",
        metavar="[META:]PATH",
        help="Supplied source document to verify against. Repeatable.",
    ),
    exclude_sources: list[str] | None = typer.Option(  # noqa: B008
        None,
        "--exclude-sources",
        metavar="URL|DOI|DOMAIN",
        help="Leave this source out of fact-check web research (up to 20). Repeatable.",
    ),
    export_path: str | None = typer.Option(
        None,
        "--export",
        metavar="PATH",
        help="Export the annotated document to PATH once the review completes (format inferred from extension: .docx).",
    ),
    start_page: int | None = typer.Option(
        None,
        "--start-page",
        metavar="PAGE",
        min=1,
        max=300,
        help="First PDF page to review (1-indexed, inclusive; PDF files only).",
    ),
    end_page: int | None = typer.Option(
        None,
        "--end-page",
        metavar="PAGE",
        min=1,
        max=300,
        help="Last PDF page to review (1-indexed, inclusive; PDF files only).",
    ),
    context: str | None = typer.Option(
        None,
        "--context",
        metavar="TEXT",
        help="Surrounding text for disambiguation only (1-1,500 chars; text drafts only, not URLs or files).",
    ),
) -> None:
    """Review a draft and its sources. Exit codes: 0 clean, 1 issues, 2 anything else.

    Costs 1 check per statement checked, plus 1 per checked citation.
    """
    _ = depth  # Deprecated silent no-op retained for 4.x compatibility; not sent on the wire.
    state: CLIState = ctx.obj
    out = state.output

    def work(client: Lenz) -> None:
        try:
            _work(client)
        except KeyboardInterrupt:
            # Never left to the CLI framework: an older typer turns it into
            # exit 1, which here means "issues found".
            raise SystemExit(130) from None

    def _work(client: Lenz) -> None:
        export_fmt: str | None = None
        if export_path:
            if detach:
                raise CLIError("Cannot combine --export with --detach.", code="invalid_usage", exit_code=2)
            suffix = Path(export_path).suffix.lower()
            if suffix not in _EXPORT_FORMATS:
                raise CLIError(
                    f"Unsupported --export extension {Path(export_path).suffix!r} (supported: .docx).",
                    code="invalid_usage",
                    exit_code=2,
                )
            export_fmt = _EXPORT_FORMATS[suffix]
            if draft and _URL.match(draft.strip()):
                raise CLIError("--export is not supported for URL drafts.", code="invalid_usage", exit_code=2)

        awaited_run_id: str | None = None
        if continue_id is not None:
            if not continue_id.strip():
                raise CLIError("--continue requires a non-empty review ID.", code="invalid_usage", exit_code=2)
            if resume is not None:
                raise CLIError("Cannot combine --continue with --resume.", code="invalid_usage", exit_code=2)
            if run_id is not None:
                raise CLIError("Cannot combine --run-id with --continue.", code="invalid_usage", exit_code=2)
            if draft or source_file:
                raise CLIError("Pass either a draft or --continue, not both.", code="invalid_usage", exit_code=2)
            if start_page is not None or end_page is not None:
                raise CLIError(
                    "Cannot combine --start-page or --end-page with --continue.", code="invalid_usage", exit_code=2
                )
            if context is not None:
                raise CLIError("Cannot combine --context with --continue.", code="invalid_usage", exit_code=2)
            if exclude_sources:
                raise CLIError("Cannot combine --exclude-sources with --continue.", code="invalid_usage", exit_code=2)
            if language is not None:
                raise CLIError("Cannot combine --language with --continue.", code="invalid_usage", exit_code=2)
            if max_assessments is not None or max_verifications is not None or max_citations is not None:
                raise CLIError(
                    "Cannot combine --max-assessments, --max-verifications, or --max-citations with --continue.",
                    code="invalid_usage",
                    exit_code=2,
                )
            if item_ids and verifiers:
                raise CLIError("Cannot combine --item-id with --verifier.", code="invalid_usage", exit_code=2)
            if max_checks is not None and max_checks < 1:
                raise CLIError("--max-checks must be at least 1 with --continue.", code="invalid_usage", exit_code=2)
            review_id = continue_id.strip()
            cont_kw: dict[str, Any] = {}
            if item_ids:
                cont_kw["item_ids"] = list(item_ids)
            if verifiers:
                cont_kw["verifiers"] = [v.strip().lower() for v in verifiers]
            if max_checks is not None:
                cont_kw["max_checks"] = max_checks
            cont_res = client.continue_review(review_id, **cont_kw)
            if isinstance(cont_res, ReviewContinueAccepted):
                cont_run_id = cont_res.continuation.run_id
                awaited_run_id = cont_run_id
                if detach:
                    _emit_continuation_detached(out, review_id, cont_run_id)
                    return
                try:
                    final = _wait_continuation(client, out, review_id, cont_run_id, timeout)
                except LenzError as exc:
                    exc.fix = f"{exc.fix} Resume with: lenz review --resume {review_id} --run-id {cont_run_id}".strip()
                    raise
            else:
                final = cont_res
        elif resume is not None:
            if not resume.strip():
                raise CLIError("--resume requires a non-empty review ID.", code="invalid_usage", exit_code=2)
            if run_id is not None and not run_id.strip():
                raise CLIError("--run-id requires a non-empty run ID.", code="invalid_usage", exit_code=2)
            if item_ids or verifiers:
                raise CLIError(
                    "Cannot combine --item-id or --verifier with --resume.", code="invalid_usage", exit_code=2
                )
            if start_page is not None or end_page is not None:
                raise CLIError(
                    "Cannot combine --start-page or --end-page with --resume.", code="invalid_usage", exit_code=2
                )
            if context is not None:
                raise CLIError("Cannot combine --context with --resume.", code="invalid_usage", exit_code=2)
            if exclude_sources:
                raise CLIError("Cannot combine --exclude-sources with --resume.", code="invalid_usage", exit_code=2)
            if draft or source_file:
                raise CLIError("Pass either a draft or --resume, not both.", code="invalid_usage", exit_code=2)
            review_id = resume.strip()
            if run_id is not None:
                cont_run_id = run_id.strip()
                awaited_run_id = cont_run_id
                try:
                    final = _wait_continuation(client, out, review_id, cont_run_id, timeout)
                except LenzError as exc:
                    exc.fix = f"{exc.fix} Resume with: lenz review --resume {review_id} --run-id {cont_run_id}".strip()
                    raise
            else:
                try:
                    final = _wait(client, out, review_id, timeout)
                except LenzError as exc:
                    # The review was accepted and may still finish: say how to get it.
                    exc.fix = f"{exc.fix} Resume with: lenz review --resume {review_id}".strip()
                    raise
        else:
            if run_id is not None:
                raise CLIError("--run-id requires --resume.", code="invalid_usage", exit_code=2)
            if item_ids:
                raise CLIError("--item-id requires --continue.", code="invalid_usage", exit_code=2)
            if start_page is not None and end_page is not None and start_page > end_page:
                raise CLIError(
                    "--start-page must be less than or equal to --end-page.", code="invalid_usage", exit_code=2
                )
            text, file_path = _resolve_draft_input(draft)
            if context is not None and file_path is not None:
                raise CLIError("--context is not supported for file uploads.", code="invalid_usage", exit_code=2)
            if context is not None and text is not None and _is_bare_url(text):
                raise CLIError("--context is not supported for URL drafts.", code="invalid_usage", exit_code=2)
            if (start_page is not None or end_page is not None) and (
                file_path is None or file_path.suffix.lower() != ".pdf"
            ):
                raise CLIError(
                    "--start-page and --end-page are only supported for local PDF (.pdf) files.",
                    code="invalid_usage",
                    exit_code=2,
                )
            if export_path:
                if file_path is not None and Path(export_path).resolve() == file_path.resolve():
                    raise CLIError(
                        "--export path must not overwrite the input draft file.",
                        code="invalid_usage",
                        exit_code=2,
                    )
                if (
                    draft
                    and draft != "-"
                    and Path(draft).is_file()
                    and Path(export_path).resolve() == Path(draft).resolve()
                ):
                    raise CLIError(
                        "--export path must not overwrite the input draft file.",
                        code="invalid_usage",
                        exit_code=2,
                    )
            citations = DEFAULT_MAX_CITATIONS if max_citations is None else max_citations
            sources = parse_source_file_args(source_file)
            if not out.json_mode:
                out.err.print(f"[dim]{escape(opening_line(max_assessments, citations))}[/dim]")
            suggest_edits = bool(export_path)
            if file_path is not None:
                review_file_kw: dict[str, Any] = {}
                if exclude_sources:
                    review_file_kw["exclude_sources"] = list(exclude_sources)
                if verifiers:
                    review_file_kw["verifiers"] = [v.strip().lower() for v in verifiers]
                started = client.review_file(
                    file_path,
                    max_checks=max_checks,
                    max_assessments=max_assessments,
                    max_verifications=max_verifications,
                    max_citations=citations,
                    suggest_edits=suggest_edits,
                    language=(language or "").strip().lower(),
                    supplied_sources=sources,
                    start_page=start_page,
                    end_page=end_page,
                    **review_file_kw,
                )
            else:
                assert text is not None
                review_kw: dict[str, Any] = {}
                if context is not None:
                    review_kw["context"] = context
                if exclude_sources:
                    review_kw["exclude_sources"] = list(exclude_sources)
                if verifiers:
                    review_kw["verifiers"] = [v.strip().lower() for v in verifiers]
                started = client.review(
                    text,
                    max_checks=max_checks,
                    max_assessments=max_assessments,
                    max_verifications=max_verifications,
                    max_citations=citations,
                    suggest_edits=suggest_edits,
                    language=(language or "").strip().lower(),
                    supplied_sources=sources,
                    **review_kw,
                )
            review_id = started.review_id
            if detach:
                _emit_detached(out, review_id)
                return
            try:
                final = _wait(client, out, review_id, timeout)
            except LenzError as exc:
                # The review was accepted and may still finish: say how to get it.
                exc.fix = f"{exc.fix} Resume with: lenz review --resume {review_id}".strip()
                raise

        if export_path and export_fmt:
            if final.status != "completed":
                raise CLIError(
                    f"Review ended with status '{final.status}'; cannot export annotated document.",
                    code="export_failed",
                    exit_code=2,
                )
            if (
                awaited_run_id is not None
                and final.continuation is not None
                and final.continuation.status != "completed"
            ):
                raise CLIError(
                    f"Continuation ended with status '{final.continuation.status}'; cannot export annotated document.",
                    code="export_failed",
                    exit_code=2,
                )
            target_path = Path(export_path)
            try:
                export_res = client.export_review(review_id, format=export_fmt)
                target_path.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=target_path.parent, delete=False) as tmp:
                    tmp.write(export_res.data)
                    tmp_path = Path(tmp.name)
                tmp_path.replace(target_path)
                out.err.print(f"[green]Saved annotated Word document to {escape(str(target_path))}[/green]")
            except LenzError as exc:
                if getattr(exc, "code", "") == "nothing_to_mark":
                    out.err.print(
                        "[yellow]Note: draft is clean (nothing to mark); skipped writing "
                        f"{escape(str(target_path))}.[/yellow]"
                    )
                else:
                    raise CLIError(
                        f"Failed to export annotated document: {exc}", code="export_failed", exit_code=2
                    ) from exc
            except OSError as exc:
                raise CLIError(f"Failed to write export file: {exc}", code="export_failed", exit_code=2) from exc

        if out.json_mode:
            if issues:
                out.emit_json(
                    client.get_review(review_id, view="issues", run_id=awaited_run_id).model_dump(mode="json")
                )
            else:
                out.emit_json(final.model_dump(mode="json"))
        else:
            render_review(out, final, issues_only=issues)
        raise SystemExit(exit_code_for_review(final))

    execute(state, needs_key=True, work=work, error_exit=EXIT_OTHER)


#: The CLI checks a draft's sources unless told otherwise. The SDK's own
#: ``review()`` default stays none, as the API's does.
DEFAULT_MAX_CITATIONS = 20


def opening_line(max_assessments: int | None, max_citations: int) -> str:
    """What the run is about to do: "Checking claims and up to 20 citations…"."""
    claims = max_assessments != 0
    if claims and max_citations:
        return f"Checking claims and up to {max_citations} citations…"
    if max_citations:
        return f"Checking up to {max_citations} citations…"
    return "Checking claims…"


def exit_code_for_review(review: ReviewFull) -> int:
    """0 clean, 1 issues_found/needs_review, 2 for every other result (or none),
    or when an awaited continuation ended failed/cancelled."""
    if review.continuation is not None and review.continuation.status in ("failed", "cancelled"):
        return EXIT_OTHER
    return _EXIT_BY_RESULT.get(review.result or "", EXIT_OTHER)


_BINARY_DOCUMENT_EXTENSIONS: tuple[str, ...] = (
    ".docx",
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".mp3",
    ".m4a",
    ".wav",
    ".ogg",
    ".webm",
)


def _is_binary_document(arg: str | None) -> bool:
    """Check if arg points to a binary document, image, or audio file
    (.docx, .pdf, .png, .jpg, .jpeg, .webp, .mp3, .m4a, .wav, .ogg, .webm).
    """
    if not arg or arg == "-" or _URL.match(arg.strip()):
        return False
    return arg.lower().endswith(_BINARY_DOCUMENT_EXTENSIONS)


def _resolve_draft_input(arg: str | None) -> tuple[str | None, Path | None]:
    """Resolve draft argument into (text, file_path).

    For binary documents, images, and audio (.docx, .pdf, .png, .jpg, .jpeg,
    .webp, .mp3, .m4a, .wav, .ogg, .webm), returns (None, path).
    For text files, URLs, or stdin, returns (text, None).
    """
    if arg is not None and _is_binary_document(arg):
        path = Path(arg)
        if not path.is_file():
            raise CLIError(
                f"No such file: {arg}",
                code="no_input",
                fix="Pass a file, '-' to read stdin, or one http(s) URL.",
                exit_code=2,
            )
        if path.stat().st_size == 0:
            raise CLIError(
                f"File is empty: {arg}",
                code="no_input",
                fix="Pass a non-empty document or image file (.docx, .pdf, .png, .jpg, .webp).",
                exit_code=2,
            )
        return None, path
    return _read_draft(arg), None


def _read_draft(arg: str | None) -> str:
    """A file path, ``-`` / a pipe for stdin, or one URL. Anything else is
    refused rather than sent as text: a mistyped file name submitted as the
    draft would be charged for a review of the file name."""
    if arg is None or arg == "-":
        return read_text_arg(arg)
    if _URL.match(arg.strip()):
        return arg.strip()
    path = Path(arg)
    if not path.is_file():
        raise CLIError(
            f"No such file: {arg}",
            code="no_input",
            fix="Pass a file, '-' to read stdin, or one http(s) URL.",
            exit_code=2,
        )
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise CLIError(f"{arg} is not UTF-8 text.", code="no_input", exit_code=2) from None
    if not text.strip():
        raise CLIError(f"{arg} is empty.", code="no_input", exit_code=2)
    return text


def _emit_detached(out: Output, review_id: str) -> None:
    if out.json_mode:
        out.emit_json({"status": "submitted", "review_id": review_id})
    else:
        out.console.print(f"Review started (review {review_id}).")
        out.console.print(f"[dim]Read it with:[/dim] lenz review --resume {review_id}")


def _emit_continuation_detached(out: Output, review_id: str, run_id: str) -> None:
    if out.json_mode:
        out.emit_json({"status": "submitted", "review_id": review_id, "run_id": run_id})
    else:
        out.console.print(f"Continuation started (review {review_id}, run {run_id}).")
        out.console.print(f"[dim]Read the review with:[/dim] lenz review --resume {review_id} --run-id {run_id}")


def _wait_continuation(client: Lenz, out: Output, review_id: str, run_id: str, timeout: float) -> ReviewFull:
    """Poll a review continuation to the end, with a live per-finding view on a terminal."""
    live_ok = not out.json_mode and sys.stderr.isatty()
    try:
        if live_ok:
            from rich.live import Live

            with Live(render_progress(None), console=out.err, refresh_per_second=8, transient=True) as live:
                return _wait_continuation_quiet(
                    client, review_id, run_id, timeout, on_update=lambda rv: live.update(render_progress(rv))
                )
        return _wait_continuation_quiet(client, review_id, run_id, timeout, on_update=None)
    except KeyboardInterrupt:
        if out.json_mode:
            out.emit_json({"status": "interrupted", "review_id": review_id, "run_id": run_id})
        else:
            out.err.print(
                f"\n[yellow]Still running server-side.[/yellow] Resume with:\n"
                f"  lenz review --resume {review_id} --run-id {run_id}"
            )
        raise SystemExit(130) from None
    except ReviewTimeout:
        raise CLIError(
            f"Timed out after {timeout:g}s; the continuation keeps running server-side.",
            code="timeout",
            fix=f"lenz review --resume {review_id} --run-id {run_id}",
            exit_code=EXIT_OTHER,
        ) from None


def _wait_continuation_quiet(
    client: Lenz, review_id: str, run_id: str, timeout: float, *, on_update: Any
) -> ReviewFull:
    try:
        return client.wait_for_review(review_id, run_id=run_id, timeout=timeout, on_update=on_update)
    except ReviewFailed as exc:
        if exc.review is None:
            raise
        return exc.review


def _wait(client: Lenz, out: Output, review_id: str, timeout: float) -> ReviewFull:
    """Poll to the end, with a live per-claim view on a terminal. A failed
    review returns its body (the caller renders it and exits 2); a timeout and
    Ctrl-C print the resume command."""
    live_ok = not out.json_mode and sys.stderr.isatty()
    try:
        if live_ok:
            from rich.live import Live

            with Live(render_progress(None), console=out.err, refresh_per_second=8, transient=True) as live:
                return _wait_quiet(client, review_id, timeout, on_update=lambda rv: live.update(render_progress(rv)))
        return _wait_quiet(client, review_id, timeout, on_update=None)
    except KeyboardInterrupt:
        if out.json_mode:
            out.emit_json({"status": "interrupted", "review_id": review_id})
        else:
            out.err.print(
                f"\n[yellow]Still running server-side.[/yellow] Resume with:\n  lenz review --resume {review_id}"
            )
        raise SystemExit(130) from None
    except ReviewTimeout:
        raise CLIError(
            f"Timed out after {timeout:g}s; the review keeps running server-side.",
            code="timeout",
            fix=f"lenz review --resume {review_id}",
            exit_code=EXIT_OTHER,
        ) from None


def _wait_quiet(client: Lenz, review_id: str, timeout: float, *, on_update: Any) -> ReviewFull:
    try:
        return client._wait_review(review_id, timeout=timeout, on_update=on_update)
    except ReviewFailed as exc:
        if exc.review is None:
            raise
        return exc.review


# ── rendering ───────────────────────────────────────────────────────────────


def _verdict_text(verdict: str | None, confidence: str | None) -> str:
    color = _VERDICT_COLOR.get(verdict or "", "white")
    conf = f" ({escape(confidence)})" if confidence else ""
    return f"[bold {color}]{escape(verdict or '?')}[/bold {color}]{conf}"


def _finding_progress_cell(f: Finding) -> Any:
    from rich.text import Text

    if f.status == "failed":
        return Text("check failed", style="red")
    vlabel = _VERIFIER_LABEL.get(f.verifier, f.verifier)
    return Text.from_markup(_verdict_text(f.verdict, f.confidence)) + Text(f"  {vlabel}", style="dim")


_TERMINAL_REVIEW_STATUSES = frozenset({"completed", "failed", "cancelled"})


def _format_run_progress(progress: RunProgress) -> str:
    msg = (progress.message or "").strip()
    if progress.total is not None and progress.total > 0:
        completed = max(0, min(progress.completed, progress.total))
        counter = f"{completed}/{progress.total}"
        return f"{msg} ({counter})" if msg else counter
    return msg


def render_progress(review: ReviewFull | None) -> Any:
    """The live stderr view: one row per finding, plus the server's progress label."""
    from rich.console import Group
    from rich.spinner import Spinner
    from rich.table import Table
    from rich.text import Text

    progress_label = (
        _format_run_progress(review.progress)
        if review is not None and review.progress is not None and review.status not in _TERMINAL_REVIEW_STATUSES
        else ""
    )
    if review is None or not review.findings:
        return Spinner("dots", text=Text(progress_label or "Reading the draft…", style="dim"))
    table = Table.grid(padding=(0, 2))
    table.add_column(justify="right", style="dim")
    table.add_column(min_width=26)
    table.add_column()
    total = max(len(review.findings), max(f.index for f in review.findings) + 1)
    for f in review.findings:
        table.add_row(f"[{f.index + 1}/{total}]", _finding_progress_cell(f), Text(_truncate(f.statement or "")))
    if progress_label:
        return Group(Spinner("dots", text=Text(progress_label, style="dim")), table)
    return table


def _count(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _summary_line(review: ReviewFull) -> str:
    """One line: the result, then counts from ``stats`` (or ``findings``), sources/domains, and checks charged."""
    st = review.stats
    parts: list[str] = []
    if st is not None and st.triage is not None:
        t = st.triage
        stat_buckets = [
            f"{st.completed} completed" if st.completed else "",
            _count(t.fix, "issue") if t.fix else "",
            f"{t.review} closer look" if t.review else "",
            f"{st.failed} failed" if st.failed else "",
            f"{st.unchecked} unchecked" if st.unchecked else "",
        ]
        joined = ", ".join(b for b in stat_buckets if b)
        parts.append(joined if joined else "no claims checked")
    elif st is not None and (st.completed or st.failed or st.unchecked):
        stat_buckets = [
            f"{st.completed} completed" if st.completed else "",
            f"{st.failed} failed" if st.failed else "",
            f"{st.unchecked} unchecked" if st.unchecked else "",
        ]
        parts.append(", ".join(b for b in stat_buckets if b))
    elif review.findings:
        completed = sum(1 for f in review.findings if f.status == "completed")
        fix = sum(1 for f in review.findings if f.triage == "fix" or (f.triage is None and f.flagged))
        closer = sum(1 for f in review.findings if f.triage == "review")
        failed = sum(1 for f in review.findings if f.status == "failed")
        stat_buckets = [
            f"{completed} completed" if completed else "",
            _count(fix, "issue") if fix else "",
            f"{closer} closer look" if closer else "",
            f"{failed} failed" if failed else "",
        ]
        joined = ", ".join(b for b in stat_buckets if b)
        parts.append(joined if joined else "no claims checked")
    else:
        parts.append("no claims checked")

    if st is not None and st.sources is not None and st.sources > 0:
        parts.append(_count(st.sources, "source"))
        if st.domains is not None and st.domains > 0:
            parts.append(_count(st.domains, "domain"))
    parts.append(f"{_count(review.credits.charged, 'check')} charged")
    run_result = review.result or ""
    label = _RESULT_LABEL.get(run_result, escape(run_result or review.status or "?"))
    return f"Review {escape(review.review_id)}: {label} — " + " · ".join(parts)


def _print_text(out: Output, text: str | None, *, style: str = "") -> None:
    """Model-written text as plain text (never markup), wrapped by hand so
    continuation lines keep the indent and no line carries trailing spaces
    into a copy or a pipe."""
    if not text:
        return
    import textwrap

    from rich.text import Text

    width = max(20, out.console.width - 2)
    for paragraph in text.splitlines() or [""]:
        for line in textwrap.wrap(paragraph, width) or [""]:
            out.console.print(Text("  " + line, style=style), soft_wrap=True)


def _print_link(out: Output, url: str) -> None:
    """A link on its own line, never wrapped by us: a terminal wraps it
    itself and keeps it one clickable link."""
    from rich.text import Text

    out.console.print(Text("  " + url, style="blue"), soft_wrap=True)


def _position_suffix(f: Finding) -> str:
    """`` · at 2-49``: where the draft first makes the statement, when the server
    placed it by offset (never for a URL draft, whose positions carry the
    passage only)."""
    first = f.positions[0] if f.positions else None
    if first is None or first.start is None or first.end is None:
        return ""
    return f" [dim]· at {first.start}-{first.end}[/dim]"


#: What a failed check says when the server gave no sentence of its own.
_COULD_NOT_CHECK = "Lenz could not check this just now. Try again."


def _failure_words(failure: Any, default: str = _COULD_NOT_CHECK) -> str:
    """The failure's own sentence: what happened (``detail``), else what to
    do (``hint``), else a neutral line. Never the raw ``code``."""
    if failure is None:
        return default
    return failure.detail or failure.hint or default


_VERIFIER_LABEL = {
    "fact": "fact check",
    "citation": "citation",
    "math": "math",
    "visual": "visual",
    "logic": "logic",
    "reference": "reference",
}

#: Actionable wording for citation ``reason`` codes when a finding has no rationale.
_CITATION_REASON_WORDS = {
    "doi_not_found": "DOI not registered",
    "page_not_found": "page not found",
    "contradicted": "contradicted",
    "quote_not_in_source": "quote not in the source",
    "not_in_source": "not in the source",
    "partly_supported": "partly supported",
    "metadata_mismatch": "reference details differ",
}

#: Why a citation could not be checked, when the server sent no hint.
_UNCHECKED_CITATION_WORDS = {
    "no_text": "The page gave no text to read.",
    "partial_text": "Only part of the page could be read, so a missing passage proves nothing.",
    "login_required": "The page needs a login.",
    "blocked": "The site did not let Lenz read the page.",
    "unsupported_site": "Lenz does not read this site.",
    "no_statement": "No sentence in the draft rests on this source.",
    "other_version": "Only a preprint could be read, and its wording may differ from the published paper.",
    "inconclusive": "The check could not decide from this page.",
    "ambiguous_reference": "The DOI could not be read off the reference with certainty.",
    "invalid_url": "This is not a public web address.",
}


def _render_finding(out: Output, f: Finding, total: int) -> None:
    """Render one canonical ``Finding`` across any verifier."""
    out.console.print(f"[bold]\\[{f.index + 1}/{total}][/bold] {escape(f.statement or '')}{_position_suffix(f)}")
    if f.status == "failed":
        out.console.print(f"  [red]Check failed:[/red] {escape(_failure_words(f.failure))}")
        if f.citation is not None:
            link = f.citation.cited.url or (f"doi:{f.citation.cited.doi}" if f.citation.cited.doi else None)
            if link:
                _print_link(out, link)
        return

    vlabel = _VERIFIER_LABEL.get(f.verifier, f.verifier)
    out.console.print(f"  {_verdict_text(f.verdict, f.confidence)} [dim]· {escape(vlabel)}[/dim]")

    if f.citation is None:
        if f.rationale:
            _print_text(out, f.rationale)
    else:
        cited = f.citation.cited
        link = cited.url or (f"doi:{cited.doi}" if cited.doi else None)
        if link:
            _print_link(out, link)
        elif cited.reference:
            _print_text(out, cited.reference, style="dim")
        if f.citation.snippet:
            out.console.print("  [dim]The source says:[/dim]")
            _print_text(out, f"\u201c{f.citation.snippet}\u201d")
        if f.citation.missing_quote:
            out.console.print("  [dim]These quoted words were not found in the source:[/dim]")
            _print_text(out, f"\u201c{f.citation.missing_quote}\u201d")
        for d in f.citation.registry.differences:
            _print_text(out, f"Your reference says {d.cited or '(none)'}; the record says {d.registered or '(none)'}.")
        if not f.citation.registry.differences and f.citation.reason == "metadata_mismatch" and f.citation.source.title:
            out.console.print("  [dim]The page at this address is titled:[/dim]")
            _print_text(out, f"\u201c{f.citation.source.title}\u201d")
        if f.triage == "not_checked":
            reason = f.citation.hint or _UNCHECKED_CITATION_WORDS.get(f.citation.reason or "", "")
            if reason:
                _print_text(out, reason, style="dim")
        elif f.rationale:
            _print_text(out, f"Reviewer's note: {f.rationale}", style="dim")
        elif f.citation.reason:
            reason_words = _CITATION_REASON_WORDS.get(f.citation.reason)
            if reason_words:
                _print_text(out, reason_words[:1].upper() + reason_words[1:] + ".", style="dim")

    if f.suggestion and f.suggestion.rewrite:
        out.console.print(f"  [dim]Suggested rewrite:[/dim] {escape(f.suggestion.rewrite)}")

    if f.fact is not None and f.fact.url:
        _print_link(out, f.fact.url)

    if f.failure is not None:
        hint = f.failure.hint or f.failure.detail or f.failure.code or "failed"
        out.console.print(f"  [yellow]Part of the check failed:[/yellow] {escape(hint)}")


def render_review(out: Output, review: ReviewFull, *, issues_only: bool = False) -> None:
    """The final result on stdout: a summary line, warnings, then one block per finding
    (or per flagged/failed/unchecked finding with ``--issues``), plus any unchecked overflow note."""
    out.console.print(_summary_line(review))
    if review.failure is not None:
        unreadable = review.failure.code == "page_unreadable"
        hint = review.failure.hint or ("The page at the link could not be read." if unreadable else None)
        out.console.print(f"[red]Failed:[/red] {escape(hint or review.failure.code or 'no reason given')}")
        if unreadable:
            out.console.print(f"  [dim]{_PASTE_THE_TEXT}[/dim]")
    elif review.status == "cancelled":
        out.console.print("[red]Cancelled.[/red]")
    cont = review.continuation
    cont_unhealthy = cont is not None and cont.status in ("failed", "cancelled")
    if cont is not None and cont.status == "failed":
        reason = (cont.failure.hint or cont.failure.code) if cont.failure is not None else None
        out.console.print(f"[red]Continuation failed:[/red] {escape(reason or 'no reason given')}")
    elif cont is not None and cont.status == "cancelled":
        out.console.print("[red]Continuation cancelled.[/red]")
    render_run_warnings(out, review.warnings)

    findings = review.findings
    total = max(len(findings), max((f.index for f in findings), default=-1) + 1)
    if issues_only:
        fix_items = [
            f for f in findings if f.status == "completed" and (f.triage == "fix" or (f.triage is None and f.flagged))
        ]
        review_items = [f for f in findings if f.status == "completed" and f.triage == "review"]
        failed_items = [f for f in findings if f.status == "failed"]
        unchecked_items = [f for f in findings if f.status == "completed" and f.triage == "not_checked"]
        for f in fix_items:
            out.console.print()
            _render_finding(out, f, total)
        for f in failed_items:
            out.console.print()
            _render_finding(out, f, total)
        if review_items:
            out.console.print("\n[bold]Needs review[/bold] [dim](worth a closer look)[/dim]")
            for f in review_items:
                out.console.print()
                _render_finding(out, f, total)
        if unchecked_items:
            out.console.print("\n[bold]Check these by hand[/bold] [dim](Lenz could not check them)[/dim]")
            for f in unchecked_items:
                out.console.print()
                _render_finding(out, f, total)
        if (
            not fix_items
            and not review_items
            and not failed_items
            and not unchecked_items
            and review.failure is None
            and not cont_unhealthy
        ):
            out.console.print("\n[green]No issues.[/green]")
        _rewrite_note(out, findings)
        _unchecked_note(out, review)
        return

    for f in findings:
        out.console.print()
        _render_finding(out, f, total)
    _rewrite_note(out, findings)
    _unchecked_note(out, review)


def _rewrite_note(out: Output, findings: list[Finding]) -> None:
    if any(f.suggestion and f.suggestion.rewrite for f in findings):
        out.console.print(
            "\n[dim]A suggested rewrite has not been verified itself: review it, or run it through "
            "`lenz check`, before you use it.[/dim]"
        )


def unchecked_found_line(review: ReviewFull | ReviewIssues) -> str:
    """ "2 more statements and 13 more citations were found but not checked.";
    ``""`` when there are none (or the draft has not been read)."""
    items = review.unchecked or []
    if not items:
        return ""
    citations = sum(1 for item in items if item.verifier == "citation")
    statements = len(items) - citations
    parts: list[str] = []
    if statements:
        parts.append(f"{statements} more {'statement' if statements == 1 else 'statements'}")
    if citations:
        parts.append(f"{citations} more {'citation' if citations == 1 else 'citations'}")
    verb = "was" if len(items) == 1 else "were"
    line = f"{' and '.join(parts)} {verb} found but not checked."
    if review.policy.max_checks is not None:
        line += f" (limit: {review.policy.max_checks})"
    return line


def _unchecked_note(out: Output, review: ReviewFull | ReviewIssues) -> None:
    line = unchecked_found_line(review)
    if line:
        out.console.print(f"\n[dim]{escape(line)}[/dim]")
