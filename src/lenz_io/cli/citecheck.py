"""``lenz citecheck`` — check a draft's citations, or statement-source pairs,
without the rest of a review: does each cited source say what the draft says
it does?

``lenz citecheck draft.md`` reads the draft's links (keep them as markdown
links in the file); ``lenz citecheck --pairs pairs.json`` sends a JSON list of
``{"statement": ..., "url": ...}`` (or ``"doi"``) objects, each checked as it
is. The count, the key numbers and each source issue print when it ends;
``--json`` (or a non-terminal stdout) prints the check's body instead.

The exit code is the check's ``outcome``, as for ``lenz review``::

    0  clean          every selected citation checked, no issue
    1  issues_found   a source does not say what the draft says it does
    2  anything else  incomplete, unchecked, failed, timed out, or an error

``--detach`` submits and prints the ``citecheck_id``;
``lenz citecheck --resume <id>`` picks it up again.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

import typer
from rich.markup import escape

from lenz_io import Lenz
from lenz_io.errors import CitecheckFailed, CitecheckTimeout, LenzError
from lenz_io.models import Citecheck, ReviewCitationIssue

from ._run import execute, parse_source_file_args, read_text_arg
from .context import CLIState
from .errors import CLIError
from .render import Output, deprecation_notice
from .review import _RESULT_LABEL, EXIT_OTHER, _count, _print_link, _print_text

_EXIT_BY_OUTCOME = {"clean": 0, "needs_review": 0, "issues_found": 1}
_URL = re.compile(r"^https?://\S+$", re.IGNORECASE)
URL_INPUT_HINT = "Send the page's text, with its links, to check the sources it cites."


def citecheck(
    ctx: typer.Context,
    draft: str = typer.Argument(None, help="The draft: a file path, or '-' (or a pipe) for stdin."),
    pairs: str = typer.Option(
        None, "--pairs", metavar="FILE.json", help="Check statement-source pairs from a JSON file instead."
    ),
    max_citations: int = typer.Option(
        None,
        "--max-citations",
        metavar="N",
        min=1,
        max=20,
        help="With a draft: check its first N sources (1-20, default 20).",
    ),
    language: str = typer.Option(
        None,
        "--language",
        metavar="CODE",
        help="Write the reasoning in this language (ISO 639-1, e.g. de). Default English.",
    ),
    detach: bool = typer.Option(False, "--detach", help="Submit and exit; print the citecheck_id to resume."),
    resume: str = typer.Option(None, "--resume", metavar="CITECHECK_ID", help="Pick up a check started earlier."),
    timeout: float = typer.Option(600.0, "--timeout", help="Max seconds to wait."),
    source_file: list[str] | None = typer.Option(  # noqa: B008
        None,
        "--source-file",
        metavar="[META:]PATH",
        help="Supplied source document to verify against. Repeatable.",
    ),
) -> None:
    """Legacy: check a draft's sources (prefer `lenz check --verifier citation`).
    Exit code: 0 clean, 1 issues, 2 other."""
    state: CLIState = ctx.obj
    out = state.output
    deprecation_notice(out, "citecheck", replacement="lenz check --verifier citation")

    def work(client: Lenz) -> None:
        try:
            _work(client)
        except KeyboardInterrupt:
            raise SystemExit(130) from None

    lang = (language or "").strip().lower()

    def _work(client: Lenz) -> None:
        if resume:
            if draft or pairs or source_file:
                raise CLIError("Pass either a draft, --pairs or --resume.", code="invalid_usage", exit_code=2)
            citecheck_id = resume
        else:
            if draft and pairs:
                raise CLIError("Pass either a draft or --pairs, not both.", code="invalid_usage", exit_code=2)
            sources = parse_source_file_args(source_file)
            if pairs:
                if max_citations is not None:
                    raise CLIError(
                        "--max-citations goes with a draft: every pair is checked.",
                        code="invalid_usage",
                        exit_code=2,
                    )
                started = client.citecheck(pairs=_read_pairs(pairs), language=lang, supplied_sources=sources)
            else:
                started = client.citecheck(
                    _read_draft(draft), max_citations=max_citations, language=lang, supplied_sources=sources
                )
            citecheck_id = started.citecheck_id
            if detach:
                _emit_detached(out, citecheck_id)
                return
        try:
            final = _wait(client, out, citecheck_id, timeout)
        except LenzError as exc:
            exc.fix = f"{exc.fix} Resume with: lenz citecheck --resume {citecheck_id}".strip()
            raise
        if out.json_mode:
            out.emit_json(final.model_dump(mode="json"))
        else:
            render_citecheck(out, final)
        raise SystemExit(exit_code_for_citecheck(final))

    execute(state, needs_key=True, work=work, error_exit=EXIT_OTHER)


def exit_code_for_citecheck(check: Citecheck) -> int:
    """0 clean/needs_review, 1 issues_found, 2 for every other result/outcome (or none)."""
    return _EXIT_BY_OUTCOME.get(check.result or check.outcome or "", EXIT_OTHER)


def _read_draft(arg: str | None) -> str:
    """A file path or ``-`` / a pipe for stdin. One URL is refused here, as
    the API refuses it: a linked page's own links cannot be read."""
    if arg is not None and _URL.match(arg.strip()):
        raise CLIError(URL_INPUT_HINT, code="url_input", exit_code=2)
    if arg is None or arg == "-":
        text = read_text_arg(arg)
    else:
        path = Path(arg)
        if not path.is_file():
            raise CLIError(
                f"No such file: {arg}",
                code="no_input",
                fix="Pass a file, '-' to read stdin, or --pairs FILE.json.",
                exit_code=2,
            )
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise CLIError(f"{arg} is not UTF-8 text.", code="no_input", exit_code=2) from None
        if not text.strip():
            raise CLIError(f"{arg} is empty.", code="no_input", exit_code=2)
    if _URL.match(text.strip()):
        raise CLIError(URL_INPUT_HINT, code="url_input", exit_code=2)
    return text


def _read_pairs(arg: str) -> list[Any]:
    """A JSON list of pair objects, or ``{"pairs": [...]}``."""
    path = Path(arg)
    if arg != "-" and not path.is_file():
        raise CLIError(f"No such file: {arg}", code="no_input", exit_code=2)
    raw = sys.stdin.read() if arg == "-" else path.read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except ValueError:
        raise CLIError(f"{arg} is not JSON.", code="no_input", exit_code=2) from None
    if isinstance(data, dict):
        data = data.get("pairs")
    if not isinstance(data, list) or not data or not all(isinstance(p, dict) for p in data):
        raise CLIError(
            f"{arg} must hold a list of pairs.",
            code="no_input",
            fix='Each pair is {"statement": "...", "url": "https://..."}, {"statement": "...", "doi": "10..."} '
            'or {"statement": "...", "cite": "372 U.S. 335"} (a citation: a legal authority or a DOI).',
            exit_code=2,
        )
    return data


def _emit_detached(out: Output, citecheck_id: str) -> None:
    if out.json_mode:
        out.emit_json({"status": "submitted", "citecheck_id": citecheck_id})
    else:
        out.console.print(f"Citation check started ({citecheck_id}).")
        out.console.print(f"[dim]Read it with:[/dim] lenz citecheck --resume {citecheck_id}")


def _wait(client: Lenz, out: Output, citecheck_id: str, timeout: float) -> Citecheck:
    """Poll to the end, with a progress line on a terminal. A failed check
    returns its body (the caller renders it and exits 2)."""
    live_ok = not out.json_mode and sys.stderr.isatty()
    try:
        if live_ok:
            from rich.live import Live

            with Live(render_progress(None), console=out.err, refresh_per_second=8, transient=True) as live:
                return _wait_quiet(client, citecheck_id, timeout, on_update=lambda c: live.update(render_progress(c)))
        return _wait_quiet(client, citecheck_id, timeout, on_update=None)
    except KeyboardInterrupt:
        if out.json_mode:
            out.emit_json({"status": "interrupted", "citecheck_id": citecheck_id})
        else:
            out.err.print(
                f"\n[yellow]Still running server-side.[/yellow] Resume with:\n  lenz citecheck --resume {citecheck_id}"
            )
        raise SystemExit(130) from None
    except CitecheckTimeout:
        raise CLIError(
            f"Timed out after {timeout:g}s; the check keeps running server-side.",
            code="timeout",
            fix=f"lenz citecheck --resume {citecheck_id}",
            exit_code=EXIT_OTHER,
        ) from None


def _wait_quiet(client: Lenz, citecheck_id: str, timeout: float, *, on_update: Any) -> Citecheck:
    try:
        return client._wait_citecheck(citecheck_id, timeout=timeout, on_update=on_update)
    except CitecheckFailed as exc:
        if exc.citecheck is None:
            raise
        return exc.citecheck


def render_progress(check: Citecheck | None) -> Any:
    """The live stderr line: "Checking sources… 3 of 10"."""
    from rich.spinner import Spinner
    from rich.text import Text

    if check is None or not check.summary.citations_selected:
        return Spinner("dots", text=Text("Reading the draft…", style="dim"))
    s = check.summary
    counts = s.citation_checks
    done = (counts.checked + counts.unchecked + counts.failed) if counts is not None else 0
    return Spinner("dots", text=Text(f"Checking sources… {done} of {s.citations_selected}", style="dim"))


def render_citecheck(out: Output, check: Citecheck) -> None:
    """The final result on stdout: one line with the result, then the count,
    the key numbers, each source issue, and what was found but not checked."""
    run_result = check.result or check.outcome or ""
    outcome = _RESULT_LABEL.get(run_result, escape(run_result or check.status or "?"))
    out.console.print(
        f"Citation check {escape(check.citecheck_id)}: {outcome} — {_count(check.credits.charged, 'check')} charged"
    )
    if check.failure is not None:
        hint = check.failure.hint or check.failure.code or "no reason given"
        out.console.print(f"[red]Failed:[/red] {escape(hint)}")
    elif check.status == "cancelled":
        out.console.print("[red]Cancelled.[/red]")
    render_citations(out, check)
    if check.status == "completed" and not check.citation_issues and not check.citation_failures:
        out.console.print("\n[green]No issues.[/green]")
    line = more_found_line(check)
    if line:
        out.console.print(f"\n[dim]{escape(line)}[/dim]")


#: The issue findings, most serious first, with the words each issue uses for them.
CITATION_FINDING_WORDS = {
    "doi_not_found": "DOI not registered",
    "page_not_found": "page not found",
    "contradicted": "contradicted",
    "quote_not_in_source": "quote not in the source",
    "not_in_source": "not in the source",
    "partly_supported": "partly supported",
    "metadata_mismatch": "reference details differ",
}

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


def _sources(n: int) -> str:
    return f"{n} {'source' if n == 1 else 'sources'}"


def citation_count_lines(check: Citecheck) -> list[str]:
    """The count heading and the line under it for a legacy ``Citecheck``."""
    s = check.summary
    skipped = getattr(s, "citations_skipped", None)
    if skipped == "switched_off":
        return []
    if skipped == "url_input":
        return ["Sources on a linked page are not checked. Paste the page's text instead to check them."]
    if skipped == "insufficient_credits":
        return ["The sources were not checked: not enough checks left."]
    if skipped:
        return ["The sources were not checked."]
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
    lines = [heading, citation_summary_line(check)]
    if other:
        verb = "was" if other == 1 else "were"
        lines.append(f"{other} more {verb} not checked: one check covers {selected}.")
    return lines


def citation_summary_line(check: Citecheck) -> str:
    """ "8 checked, 7 with a problem. 2 could not be checked." """
    s = check.summary
    counts = s.citation_checks
    checked = counts.checked if counts is not None else 0
    not_checked = (counts.unchecked + counts.failed) if counts is not None else 0
    problems = s.citation_issues or len(check.citation_issues)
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
        if i.snippet:
            out.console.print("  [dim]The source says:[/dim]")
            _print_text(out, f"\u201c{i.snippet}\u201d")
        if i.rationale:
            _print_text(out, f"Reviewer's note: {i.rationale}", style="dim")
    elif i.source == "quote" and (i.missing_quote or i.quotes):
        out.console.print("  [dim]These quoted words were not found in the source:[/dim]")
        for q in [i.missing_quote] if i.missing_quote else i.quotes:
            _print_text(out, f"\u201c{q}\u201d")
    elif i.source == "metadata":
        for d in i.metadata_differences:
            _print_text(out, f"Your reference says {d.cited or '(none)'}; the record says {d.registered or '(none)'}.")
        if not i.metadata_differences and i.page_title:
            out.console.print("  [dim]The page at this address is titled:[/dim]")
            _print_text(out, f"\u201c{i.page_title}\u201d")
    if i.failure is not None:
        hint = i.failure.hint or i.failure.code or "failed"
        out.console.print(f"  [yellow]Part of the check failed:[/yellow] {escape(hint)}")


def render_citations(out: Output, check: Citecheck) -> None:
    """Render citation counts, issues, failures, and unchecked rows for ``Citecheck``."""
    lines = citation_count_lines(check)
    if not lines:
        return
    out.console.print()
    out.console.print(f"[bold]{escape(lines[0])}[/bold]")
    for line in lines[1:]:
        out.console.print(escape(line))
    total = check.summary.citations_selected or 0
    for i in check.citation_issues:
        out.console.print()
        _render_citation_issue(out, i, total)
    for f in check.citation_failures:
        out.console.print()
        label = f"source {f.citation_index + 1}/{total}" if total else f"source {f.citation_index + 1}"
        link = f.cited_url or (f"doi:{f.doi}" if f.doi else f.reference or "")
        out.console.print(f"[bold]\\[{label}][/bold] [yellow]Could not be checked this time.[/yellow]")
        if link:
            _print_link(out, link)
        hint = f.failure.hint if f.failure else None
        if hint:
            _print_text(out, hint, style="dim")
    unchecked = [c for c in check.citations if c.result is not None and c.result.finding == "unchecked"]
    if unchecked:
        out.console.print("\n[bold]Check these by hand[/bold] [dim](Lenz could not check them)[/dim]")
        for c in unchecked:
            label = f"source {c.index + 1}/{total}" if total else f"source {c.index + 1}"
            link = c.cited_url or (f"doi:{c.doi}" if c.doi else c.reference or "")
            reason = c.check.hint or _UNCHECKED_WORDS.get(c.check.unchecked_reason or "", "It could not be checked.")
            out.console.print(f"[bold]\\[{label}][/bold] {escape(reason)}")
            if link:
                _print_link(out, link)
    if check.citation_issues:
        out.console.print(
            "\n[dim]A reviewer's note is reasoning, not a checked source; the quoted passage is from the page.[/dim]"
        )


def more_found_line(check: Citecheck) -> str:
    """Overflow citations count for ``Citecheck``."""
    citations = len(check.more_citations or [])
    if not citations:
        return ""
    verb = "was" if citations == 1 else "were"
    return f"{citations} more {'citation' if citations == 1 else 'citations'} {verb} found but not checked."
