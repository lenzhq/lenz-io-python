"""``lenz review`` — review a whole draft in one call: every claim gets an
initial check, the ones that look wrong or uncertain escalate to full source
verification, and the issues come back with suggested rewrites.

Progress is shown by default on a terminal: initial verdicts print as soon as
they are in, and each row is rewritten when its verification lands. The final
result goes to stdout; ``--json`` (or a non-terminal stdout) prints the review
body instead.

The exit code is the review's ``outcome``, so a CI step can gate on it and
never read an outage as a clean draft::

    0  clean          every selected claim checked, no issue
    1  issues_found   at least one claim is False, Mostly False or Mixed (or
                      has No Public Record), or a source does not say what
                      the draft says it does
    2  anything else  incomplete, unchecked, failed, timed out, or an error
                      (a bad key, no checks left, a bad flag)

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
from lenz_io.errors import LenzError, ReviewFailed, ReviewTimeout
from lenz_io.models import Citecheck, ReviewCitationIssue, ReviewClaim, ReviewFull, ReviewIssues, RunProgress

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
_EXIT_BY_OUTCOME = {"clean": EXIT_CLEAN, "needs_review": EXIT_CLEAN, "issues_found": EXIT_ISSUES}

_URL = re.compile(r"^https?://\S+$", re.IGNORECASE)

_OUTCOME_LABEL = {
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
        max=100,
        help="Check at most N items across all verifiers (0-100, default 30).",
    ),
    max_assessments: int = typer.Option(
        None,
        "--max-assessments",
        metavar="N",
        min=0,
        max=100,
        help="Assess at most N claims (0-100, default 30; 0 = no claim, e.g. with --max-citations).",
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
    resume: str = typer.Option(None, "--resume", metavar="REVIEW_ID", help="Pick up a review started earlier."),
    timeout: float = typer.Option(600.0, "--timeout", help="Max seconds to wait."),
    source_file: list[str] | None = typer.Option(  # noqa: B008
        None,
        "--source-file",
        metavar="[META:]PATH",
        help="Supplied source document to verify against. Repeatable.",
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
) -> None:
    """Review a draft and its sources. Exit codes: 0 clean, 1 issues, 2 anything else.

    Costs 1 check per statement checked, plus 1 per checked citation; escalating a statement
    costs nothing extra.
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

        if resume:
            if start_page is not None or end_page is not None:
                raise CLIError(
                    "Cannot combine --start-page or --end-page with --resume.", code="invalid_usage", exit_code=2
                )
            if draft or source_file:
                raise CLIError("Pass either a draft or --resume, not both.", code="invalid_usage", exit_code=2)
            review_id = resume
        else:
            if start_page is not None and end_page is not None and start_page > end_page:
                raise CLIError(
                    "--start-page must be less than or equal to --end-page.", code="invalid_usage", exit_code=2
                )
            text, file_path = _resolve_draft_input(draft)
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
                )
            else:
                assert text is not None
                started = client.review(
                    text,
                    max_checks=max_checks,
                    max_assessments=max_assessments,
                    max_verifications=max_verifications,
                    max_citations=citations,
                    suggest_edits=suggest_edits,
                    language=(language or "").strip().lower(),
                    supplied_sources=sources,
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
                out.emit_json(client.get_review(review_id, view="issues").model_dump(mode="json"))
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
    """0 clean/needs_review, 1 issues_found, 2 for every other result/outcome (or none)."""
    return _EXIT_BY_OUTCOME.get(review.result or review.outcome or "", EXIT_OTHER)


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


def _progress_cell(c: ReviewClaim) -> Any:
    from rich.spinner import Spinner
    from rich.text import Text

    a, v = c.assessment, c.verification
    if a.status in ("pending", "running", ""):
        return Spinner("dots", text=Text("checking…", style="dim"))
    if a.status == "failed":
        return Text("check failed", style="red")
    quick = Text.from_markup(_verdict_text(a.verdict, a.confidence))
    if v is None:
        return quick
    if v.status == "processing":
        return Spinner("dots", text=quick + Text("  researching…", style="dim"))
    if v.status == "failed":
        return quick + Text("  verification failed", style="red")
    return Text.from_markup(_verdict_text(v.verdict, v.confidence)) + Text("  verified", style="dim")


_TERMINAL_REVIEW_STATUSES = frozenset({"completed", "failed", "cancelled"})


def _format_run_progress(progress: RunProgress) -> str:
    msg = (progress.message or "").strip()
    if progress.total is not None and progress.total > 0:
        completed = max(0, min(progress.completed, progress.total))
        counter = f"{completed}/{progress.total}"
        return f"{msg} ({counter})" if msg else counter
    return msg


def render_progress(review: ReviewFull | None) -> Any:
    """The live stderr view: one row per claim, each rewritten as it moves."""
    from rich.console import Group
    from rich.spinner import Spinner
    from rich.table import Table
    from rich.text import Text

    progress_label = (
        _format_run_progress(review.progress)
        if review is not None and review.progress is not None and review.status not in _TERMINAL_REVIEW_STATUSES
        else ""
    )
    if review is None or (not review.claims and not review.summary.citations_selected):
        return Spinner("dots", text=Text(progress_label or "Reading the draft…", style="dim"))
    table = Table.grid(padding=(0, 2))
    table.add_column(justify="right", style="dim")
    table.add_column(min_width=26)
    table.add_column()
    n = len(review.claims)
    for c in review.claims:
        table.add_row(f"[{c.index + 1}/{n}]", _progress_cell(c), Text(_truncate(c.claim or "")))
    progress = _citation_progress(review)
    if progress:
        table.add_row("", Text(progress, style="dim"), Text(""))
    if progress_label:
        return Group(Spinner("dots", text=Text(progress_label, style="dim")), table)
    return table


def _citation_progress(review: ReviewFull) -> str:
    """ "7 of 10 sources checked" while the citation checks run."""
    s = review.summary
    if not review.policy.max_citations or not s.citations_selected:
        return ""
    counts = s.citation_checks
    done = (counts.checked + counts.unchecked + counts.failed) if counts is not None else 0
    return f"{done} of {s.citations_selected} {'source' if s.citations_selected == 1 else 'sources'} checked"


def _count(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _summary_line(review: ReviewFull) -> str:
    """One line: the outcome, then where every claim landed. The issue set is
    the server's (False, Mostly False, Mixed, No Public Record), so a claim is
    an issue, true or mostly true, failed, or not checked: four buckets say it
    all."""
    s = review.summary
    selected = s.claims_selected or 0
    if not selected:
        st = review.stats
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
            parts = [joined] if joined else ["no claims checked"]
        elif st is not None and (st.checked or st.issues or st.failed or st.unchecked):
            stat_buckets = [
                f"{st.checked} checked" if st.checked else "",
                _count(st.issues, "issue") if st.issues else "",
                f"{st.failed} failed" if st.failed else "",
                f"{st.unchecked} unchecked" if st.unchecked else "",
            ]
            parts = [", ".join(b for b in stat_buckets if b)]
        else:
            parts = ["no claims checked"]
    else:
        issues = len(review.issues)
        fine = sum(1 for c in review.claims if c.result is not None and not c.result.is_issue)
        failed = len(review.failures)
        unchecked = max(0, selected - issues - fine - failed)
        buckets = [
            _count(issues, "issue") if issues else "",
            f"{fine} true or mostly true" if fine else "",
            f"{failed} failed" if failed else "",
            f"{unchecked} not checked" if unchecked else "",
        ]
        parts = [f"{_count(selected, 'claim')}: " + ", ".join(b for b in buckets if b)]
    if s.verifications and s.verifications.planned:
        parts.append(f"{s.verifications.completed} of {s.verifications.planned} verified")
    if review.stats is not None and review.stats.sources is not None and review.stats.sources > 0:
        parts.append(_count(review.stats.sources, "source"))
        if review.stats.domains is not None and review.stats.domains > 0:
            parts.append(_count(review.stats.domains, "domain"))
    parts.append(f"{_count(review.credits.charged, 'check')} charged")
    run_result = review.result or review.outcome or ""
    outcome = _OUTCOME_LABEL.get(run_result, escape(run_result or review.status or "?"))
    return f"Review {escape(review.review_id)}: {outcome} — " + " · ".join(parts)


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


def _position_suffix(c: ReviewClaim) -> str:
    """`` · at 2-49``: where the draft first makes the claim, when the server
    placed it by offset (never for a URL draft, whose positions carry the
    passage only, or an older server)."""
    first = c.positions[0] if c.positions else None
    if first is None or first.start is None or first.end is None:
        return ""
    return f" [dim]· at {first.start}-{first.end}[/dim]"


#: Why a claim was not verified against sources, in words (the server's
#: ``disposition``). ``planned`` (it was) and an empty value say nothing; a
#: disposition added later reads as the plain line, never as its code.
_NOT_DEEP_CHECKED = {
    "cap": "Not verified: the review's limit on verifications was reached.",
    "credits": "Not verified: there were not enough checks left.",
    "account_cap": "Not verified: the account's limit on running verifications was reached.",
}


def _not_deep_checked(disposition: str | None, *, only_when_matched: bool = False) -> str | None:
    """The line for a claim that got no full verification, or ``None``. A claim no
    rule selected (``not_selected``) is a line only where it is an issue (the
    issues view); a full row already shows its initial verdict alone."""
    if not disposition or disposition == "planned":
        return None
    if disposition in _NOT_DEEP_CHECKED:
        return _NOT_DEEP_CHECKED[disposition]
    return None if only_when_matched else "Not verified."


#: What a failed check says when the server gave no sentence of its own.
_COULD_NOT_CHECK = "Lenz could not check this just now. Try again."


def _failure_words(failure: Any, default: str = _COULD_NOT_CHECK) -> str:
    """The failure's own sentence: what happened (``detail``), else what to
    do (``hint``), else a neutral line. Never the raw ``code``."""
    if failure is None:
        return default
    return failure.detail or failure.hint or default


#: The stage a failed row names, in the words the rest of the output uses.
_STAGE_WORDS = {"assessment": "Check", "verification": "Verification"}


def _render_claim(out: Output, c: ReviewClaim, n: int) -> None:
    out.console.print(f"[bold]\\[{c.index + 1}/{n}][/bold] {escape(c.claim or '')}{_position_suffix(c)}")
    a, v = c.assessment, c.verification
    if a.status == "failed":
        out.console.print(f"  [red]Check failed:[/red] {escape(_failure_words(a.failure))}")
        return
    if v is not None and v.status == "completed":
        out.console.print(f"  {_verdict_text(v.verdict, v.confidence)} [dim]· fact check[/dim]")
        if v.content_status != "available":
            out.console.print(f"  [dim]Its text has since been removed ({escape(v.verification_id or '')}).[/dim]")
        _print_text(out, v.key_finding)
        if v.suggested_rewrite:
            out.console.print(f"  [dim]Suggested rewrite:[/dim] {escape(v.suggested_rewrite)}")
        if v.url:
            _print_link(out, v.url)
        return
    out.console.print(f"  {_verdict_text(a.verdict, a.confidence)} [dim]· fact check[/dim]")
    _print_text(out, a.rationale, style="dim")
    if v is not None and v.status == "failed":
        sentence = _failure_words(v.failure, "Verification failed.")
        out.console.print(f"  [red]Verification failed:[/red] {escape(sentence)}")
    elif c.escalation is not None:
        words = _not_deep_checked(c.escalation.disposition, only_when_matched=True)
        if words:
            out.console.print(f"  [dim]{words}[/dim]")


def _render_issue(out: Output, i: Any, n: int) -> None:
    out.console.print(f"[bold]\\[{i.claim_index + 1}/{n}][/bold] {escape(i.claim or '')}")
    out.console.print(f"  {_verdict_text(i.verdict, i.confidence)} [dim]· fact check[/dim]")
    if i.source == "verification":
        _print_text(out, i.key_finding)
    else:
        _print_text(out, i.rationale, style="dim")
    if i.suggested_rewrite:
        out.console.print(f"  [dim]Suggested rewrite:[/dim] {escape(i.suggested_rewrite)}")
    if i.failure is not None:
        out.console.print(f"  [red]Verification failed:[/red] {escape(_failure_words(i.failure))}")
    elif i.source != "verification" and i.escalation is not None:
        words = _not_deep_checked(i.escalation.disposition)
        if words:
            out.console.print(f"  [dim]{words}[/dim]")
    if i.url:
        _print_link(out, i.url)


def render_review(out: Output, review: ReviewFull, *, issues_only: bool = False) -> None:
    """The final result on stdout: a summary line, then one block per claim
    (or per issue with ``--issues``): claim, verdict, the key finding
    (verification) or the reviewers' note (assessment), and the suggested rewrite."""
    out.console.print(_summary_line(review))
    if review.failure is not None:
        unreadable = review.failure.code == "page_unreadable"
        hint = review.failure.hint or ("The page at the link could not be read." if unreadable else None)
        out.console.print(f"[red]Failed:[/red] {escape(hint or review.failure.code or 'no reason given')}")
        if unreadable:
            # A link the review could not read: the draft's text is what to send.
            out.console.print(f"  [dim]{_PASTE_THE_TEXT}[/dim]")
    elif review.status == "cancelled":
        out.console.print("[red]Cancelled.[/red]")
    render_run_warnings(out, review.warnings)
    n = review.summary.claims_selected or len(review.claims)
    if issues_only:
        for i in review.issues:
            out.console.print()
            _render_issue(out, i, n)
        for f in review.failures:
            out.console.print()
            out.console.print(f"[bold]\\[{f.claim_index + 1}/{n}][/bold] {escape(f.claim or '')}")
            stage = _STAGE_WORDS.get(f.stage, "Check")
            out.console.print(f"  [red]{stage} failed:[/red] {escape(_failure_words(f.failure))}")
        uncertain = _low_confidence_claims(review)
        if uncertain:
            out.console.print("\n[bold]Low confidence[/bold] [dim](not an issue, but worth a second look)[/dim]")
            for c in uncertain:
                out.console.print()
                _render_claim(out, c, n)
        if (
            not review.issues
            and not review.failures
            and not review.citation_issues
            and not review.citation_failures
            and review.failure is None
        ):
            out.console.print("\n[green]No issues.[/green]")
        _rewrite_note(out, review)
        render_citations(out, review)
        _more_note(out, review)
        return
    for c in review.claims:
        out.console.print()
        _render_claim(out, c, n)
    _rewrite_note(out, review)
    render_citations(out, review)
    _more_note(out, review)


def _low_confidence_claims(review: ReviewFull) -> list[ReviewClaim]:
    """Claims whose final verdict is not an issue but carries low confidence."""
    return [c for c in review.claims if c.result is not None and not c.result.is_issue and c.result.confidence == "low"]


def _rewrite_note(out: Output, review: ReviewFull) -> None:
    if any(i.suggested_rewrite for i in review.issues):
        out.console.print(
            "\n[dim]A suggested rewrite has not been verified itself: review it, or run it through "
            "`lenz verify`, before you use it.[/dim]"
        )


# ── citations (--citations) ─────────────────────────────────────────────────

#: The issue findings, most serious first, with the words each issue uses for
#: them.
CITATION_FINDING_WORDS = {
    "doi_not_found": "DOI not registered",
    "page_not_found": "page not found",
    "contradicted": "contradicted",
    "quote_not_in_source": "quote not in the source",
    "not_in_source": "not in the source",
    "partly_supported": "partly supported",
    "metadata_mismatch": "reference details differ",
}


def _sources(n: int) -> str:
    return f"{n} {'source' if n == 1 else 'sources'}"


#: A body that carries citation rows: a review (either view) or a citation check.
CitedBody = ReviewFull | ReviewIssues | Citecheck


#: Why a source could not be checked, when the server sent no hint.
_UNCHECKED_WORDS = {
    "no_text": "The page gave no text to read.",
    "partial_text": "Only part of the page could be read, so a missing passage proves nothing.",
    "login_required": "The page needs a login.",
    "unsupported_site": "Lenz does not read this site.",
    "no_statement": "No sentence in the draft rests on this source.",
    "other_version": "Only a preprint could be read, and its wording may differ from the published paper.",
    "inconclusive": "The check could not decide from this page.",
    "ambiguous_reference": "The DOI could not be read off the reference with certainty.",
    "invalid_url": "This is not a public web address.",
}


def citation_count_lines(review: CitedBody) -> list[str]:
    """The count heading and the line under it, as plain text; ``[]`` when
    the review checks no citation (``policy.max_citations`` is 0) or
    ``citations_skipped`` is ``switched_off``.

    While checks run: the heading, then "Lenz checks…". Once every row has
    ended: the heading, then the key numbers, then (over the cap) how many
    more were not checked. A citation check always checks its citations."""
    s = review.summary
    skipped = getattr(s, "citations_skipped", None)
    if skipped == "switched_off":
        return []
    if skipped == "url_input":
        return ["Sources on a linked page are not checked. Paste the page's text instead to check them."]
    if skipped == "insufficient_credits":
        return ["The sources were not checked: not enough checks left."]
    if skipped:
        return ["The sources were not checked."]
    is_check = isinstance(review, Citecheck)
    if not is_check and not review.policy.max_citations:
        return []
    found = s.citations_found
    if found is None:
        return []
    if found == 0:
        return ["No links found in the draft, so no sources were checked."]
    heading = f"{_sources(found)} cited in your draft"
    selected = s.citations_selected or 0
    other = max(0, found - selected)
    counts = s.citation_checks
    ended = counts is not None and counts.checked + counts.unchecked + counts.failed >= selected
    if not ended or counts is None:
        if other:
            verb = "is" if other == 1 else "are"
            return [
                heading,
                f"Lenz checks the first {selected}: does the source say what your draft says it does. "
                f"The other {other} {verb} not checked; one check covers at most {selected}.",
            ]
        return [heading, "Lenz checks each one: does the source say what your draft says it does."]
    lines = [heading, citation_summary_line(review)]
    if other:
        verb = "was" if other == 1 else "were"
        lines.append(f"{other} more {verb} not checked: one check covers {selected}.")
    return lines


def citation_summary_line(review: CitedBody) -> str:
    """ "8 checked, 7 with a problem. 2 could not be checked."

    The key numbers only: citations checked, those with a problem (the
    citation issues) and those that could not be checked (for a reason of the
    page, the draft or ours). Each part only when it is not zero."""
    s = review.summary
    counts = s.citation_checks
    checked = counts.checked if counts is not None else 0
    not_checked = (counts.unchecked + counts.failed) if counts is not None else 0
    problems = s.citation_issues or len(review.citation_issues)
    first = [f"{checked} checked"] if checked else []
    if problems:
        first.append(f"{problems} with a problem")
    parts = [", ".join(first) + "."] if first else []
    if not_checked:
        parts.append(f"{not_checked} could not be checked.")
    return " ".join(parts) or "0 checked."


def _finding_words(finding: str) -> str:
    words = CITATION_FINDING_WORDS.get(finding, finding.replace("_", " "))
    return words[:1].upper() + words[1:]


def _render_citation_issue(out: Output, i: ReviewCitationIssue, total: int) -> None:
    """Finding, the draft's sentence, the link, then the evidence."""
    label = f"source {i.citation_index + 1}/{total}" if total else f"source {i.citation_index + 1}"
    out.console.print(f"[bold]\\[{label}][/bold] [red]{escape(_finding_words(i.finding))}[/red]")
    _print_text(out, i.statement)
    link = i.cited_url or (f"doi:{i.doi}" if i.doi else None)
    if link:
        _print_link(out, link)
    elif i.reference:
        _print_text(out, i.reference, style="dim")
    if i.source == "support":
        # "Not in the source" carries no passage, only the reason: print the
        # reason whenever there is one.
        if i.snippet:
            out.console.print("  [dim]The source says:[/dim]")
            _print_text(out, f"\u201c{i.snippet}\u201d")
        if i.rationale:
            _print_text(out, f"Reviewer's note: {i.rationale}", style="dim")
    elif i.source == "quote" and (i.missing_quote or i.quotes):
        out.console.print("  [dim]These quoted words were not found in the source:[/dim]")
        # The excerpt the check did not find; an older body names none, so
        # every quote is shown.
        for q in [i.missing_quote] if i.missing_quote else i.quotes:
            _print_text(out, f"\u201c{q}\u201d")
    elif i.source == "metadata":
        for d in i.metadata_differences:
            _print_text(out, f"Your reference says {d.cited or '(none)'}; the record says {d.registered or '(none)'}.")
        # No differences listed: the reference was compared with the page at
        # its own address, not with a registry record, and the page is
        # another work.
        if not i.metadata_differences and i.page_title:
            out.console.print("  [dim]The page at this address is titled:[/dim]")
            _print_text(out, f"“{i.page_title}”")
    if i.failure is not None:
        hint = i.failure.hint or i.failure.code or "failed"
        out.console.print(f"  [yellow]Part of the check failed:[/yellow] {escape(hint)}")


def render_citations(out: Output, review: CitedBody) -> None:
    """After the claims: the count line and the summary line, then the
    citation issues, then the citations that could not be checked this time."""
    lines = citation_count_lines(review)
    if not lines:
        return
    out.console.print()
    out.console.print(f"[bold]{escape(lines[0])}[/bold]")
    for line in lines[1:]:
        out.console.print(escape(line))
    total = review.summary.citations_selected or 0
    for i in review.citation_issues:
        out.console.print()
        _render_citation_issue(out, i, total)
    for f in review.citation_failures:
        out.console.print()
        label = f"source {f.citation_index + 1}/{total}" if total else f"source {f.citation_index + 1}"
        link = f.cited_url or (f"doi:{f.doi}" if f.doi else f.reference or "")
        out.console.print(f"[bold]\\[{label}][/bold] [yellow]Could not be checked this time.[/yellow]")
        if link:
            _print_link(out, link)
        hint = f.failure.hint if f.failure else None
        if hint:
            _print_text(out, hint, style="dim")
    unchecked = [
        c for c in getattr(review, "citations", []) if c.result is not None and c.result.finding == "unchecked"
    ]
    if unchecked:
        out.console.print("\n[bold]Check these by hand[/bold] [dim](Lenz could not check them)[/dim]")
        for c in unchecked:
            label = f"source {c.index + 1}/{total}" if total else f"source {c.index + 1}"
            link = c.cited_url or (f"doi:{c.doi}" if c.doi else c.reference or "")
            reason = c.check.hint or _UNCHECKED_WORDS.get(c.check.unchecked_reason or "", "It could not be checked.")
            out.console.print(f"[bold]\\[{label}][/bold] {escape(reason)}")
            if link:
                _print_link(out, link)
    if review.citation_issues:
        out.console.print(
            "\n[dim]A reviewer's note is reasoning, not a checked source; the quoted passage is from the page.[/dim]"
        )


def more_found_line(review: CitedBody) -> str:
    """ "2 more claims and 13 more citations were found but not checked.";
    ``""`` when there are none (or the draft has not been read)."""
    claims = len(getattr(review, "more_claims", None) or [])
    citations = len(review.more_citations or [])
    parts = []
    if claims:
        parts.append(f"{claims} more {'claim' if claims == 1 else 'claims'}")
    if citations:
        parts.append(f"{citations} more {'citation' if citations == 1 else 'citations'}")
    if not parts:
        return ""
    verb = "was" if claims + citations == 1 else "were"
    return f"{' and '.join(parts)} {verb} found but not checked."


def _more_note(out: Output, review: ReviewFull | ReviewIssues) -> None:
    line = more_found_line(review)
    if line:
        out.console.print(f"\n[dim]{escape(line)}[/dim]")
