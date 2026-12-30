"""Output rendering — the single boundary between pretty (TTY) and machine
(``--json``) output.

``--json`` is forced on whenever stdout is not a TTY, so piping
(``lenz check ... | jq``) always yields clean JSON even without the flag.
Progress/spinners go to **stderr** so ``--json`` stdout stays a single object.
"""

from __future__ import annotations

import contextlib
import json
import sys
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

from rich.console import Console
from rich.markup import escape

from lenz_io.models import Check, ExtractedClaims, Finding, RunWarning, Usage

#: Colors for the unified ``2027-02-01`` 5-verdict scale + ``Not checked``.
_VERDICT_COLOR = {
    "Supported": "green",
    "Partly supported": "yellow",
    "Insufficient evidence": "yellow",
    "Partly contradicted": "dark_orange3",
    "Contradicted": "red",
    "Not checked": "grey62",
}

_CITATION_REASON_WORDS = {
    "doi_not_found": "DOI not registered",
    "page_not_found": "page not found",
    "contradicted": "contradicted",
    "quote_not_in_source": "quote not in the source",
    "not_in_source": "not in the source",
    "partly_supported": "partly supported",
    "metadata_mismatch": "reference details differ",
}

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


def _model_json(model: Any) -> Any:
    if hasattr(model, "model_dump"):
        return model.model_dump(mode="json")
    return model


class Output:
    """Owns the stdout/stderr consoles and the json-vs-pretty decision."""

    def __init__(self, *, json_mode: bool, no_color: bool) -> None:
        self._stdout_tty = sys.stdout.isatty()
        self.json_mode = json_mode or not self._stdout_tty
        self.console = Console(no_color=no_color or not self._stdout_tty, highlight=False)
        self.err = Console(stderr=True, no_color=no_color, highlight=False)

    def emit_json(self, payload: Any) -> None:
        sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")

    def note(self, text: str) -> None:
        if not self.json_mode:
            self.err.print(text)

    def working(self, label: str) -> contextlib.AbstractContextManager[Any]:
        if self.json_mode or not sys.stderr.isatty():
            return contextlib.nullcontext()
        return self.err.status(label)

    def error(self, payload: dict[str, Any], text: str) -> None:
        if self.json_mode:
            self.emit_json(payload)
        else:
            self.err.print(f"[red]Error:[/red] {text}")


def render_extract(out: Output, result: ExtractedClaims) -> None:
    if out.json_mode:
        out.emit_json(_model_json(result))
        return
    statements: list[str] = []
    for found in result.statements:
        s = (found.statement or "").strip()
        if s and s not in statements:
            statements.append(s)
    if len(statements) > 1:
        out.console.print(f"[bold]{len(statements)} statements found:[/bold]")
        for i, stmt in enumerate(statements, 1):
            out.console.print(f"  {i}. {escape(stmt)}")
            _render_positions(out, result, stmt, indent="     ")
    elif statements:
        out.console.print(f"[bold]Statement:[/bold] {escape(statements[0])}")
        _render_positions(out, result, statements[0], indent="  ")
    elif result.status == "no_match":
        out.console.print("[dim]No statements matched the focus.[/dim]")
        return
    else:
        out.console.print("[dim]No checkable statement found in that text.[/dim]")
        return

    if result.language:
        out.console.print(f"[dim]Language: {escape(result.language)}[/dim]")

    if len(statements) == 1:
        out.console.print(f'\n[dim]Check it:[/dim] lenz check "{escape(statements[0])}"')


def _render_positions(out: Output, result: ExtractedClaims, statement: str, *, indent: str) -> None:
    for loc in result.statements:
        if (loc.statement or "").strip() != statement:
            continue
        for pos in loc.positions or []:
            span = f"{pos.start}-{pos.end}: " if pos.start is not None and pos.end is not None else ""
            passage = f'"{pos.text}"' if pos.text is not None else ""
            out.console.print(f"{indent}at {span}{passage}".rstrip(), markup=False, highlight=False)
        return


def render_run_warnings(out: Output, warnings: Sequence[RunWarning]) -> None:
    for w in warnings:
        msg = (w.message or "").strip()
        if not msg:
            continue
        label = f"{w.verifier}: " if w.verifier else ""
        out.console.print(f"[yellow]Warning:[/yellow] {escape(label + msg)}")


def _print_indented(out: Output, text: str, *, indent: str, style: str | None = None) -> None:
    out.console.print(indent + text, style=style, markup=False, highlight=False)


def render_citation_details(out: Output, f: Finding, *, indent: str = "  ") -> None:
    """Render citation details (cited link, source snippet, missing quote,
    registry differences, and reason/rationale) with Rich markup safely disabled."""
    if f.citation is None:
        return
    cited = f.citation.cited
    link = cited.url or (f"doi:{cited.doi}" if cited.doi else None)
    if link:
        _print_indented(out, link, indent=indent, style="dim")
    elif cited.reference:
        _print_indented(out, cited.reference, indent=indent, style="dim")
    if f.citation.snippet:
        out.console.print(f"{indent}[dim]The source says:[/dim]")
        _print_indented(out, f"\u201c{f.citation.snippet}\u201d", indent=indent)
    if f.citation.missing_quote:
        out.console.print(f"{indent}[dim]These quoted words were not found in the source:[/dim]")
        _print_indented(out, f"\u201c{f.citation.missing_quote}\u201d", indent=indent)
    for d in f.citation.registry.differences:
        _print_indented(
            out,
            f"Your reference says {d.cited or '(none)'}; the record says {d.registered or '(none)'}.",
            indent=indent,
        )
    if not f.citation.registry.differences and f.citation.reason == "metadata_mismatch" and f.citation.source.title:
        out.console.print(f"{indent}[dim]The page at this address is titled:[/dim]")
        _print_indented(out, f"\u201c{f.citation.source.title}\u201d", indent=indent)
    if f.effective_triage == "not_checked":
        reason = f.citation.hint or _UNCHECKED_CITATION_WORDS.get(f.citation.reason or "", "")
        if reason:
            _print_indented(out, reason, indent=indent, style="dim")
    elif f.rationale:
        _print_indented(out, f"Reviewer's note: {f.rationale}", indent=indent, style="dim")
    elif f.citation.reason:
        reason_words = _CITATION_REASON_WORDS.get(f.citation.reason)
        if reason_words:
            _print_indented(out, reason_words[:1].upper() + reason_words[1:] + ".", indent=indent, style="dim")


def render_check(out: Output, result: Check) -> None:
    if out.json_mode:
        out.emit_json(_model_json(result))
        return
    render_run_warnings(out, result.warnings)
    findings = result.findings or []
    if not findings:
        out.console.print("[dim]No findings returned.[/dim]")
    else:
        for f in findings:
            color = _VERDICT_COLOR.get(f.verdict or "", "white")
            detail = (
                f.failure.code
                if f.status == "failed" and f.failure and f.failure.code
                else (f.confidence or f.verifier)
            )
            stmt = f.statement or ""
            verdict_label = f.verdict or ("Failed" if f.status == "failed" else "?")
            out.console.print(f"[{color}]{escape(verdict_label)}[/{color}] ({escape(detail)}) — {escape(stmt)}")
            if f.status == "failed":
                hint = (f.failure.hint or f.failure.detail or f.failure.code) if f.failure else "Check failed."
                out.console.print(f"    [red]Check failed:[/red] {escape(hint or 'Check failed.')}")
                if f.citation is not None:
                    link = f.citation.cited.url or (f"doi:{f.citation.cited.doi}" if f.citation.cited.doi else None)
                    if link:
                        _print_indented(out, link, indent="    ", style="dim")
                continue
            if f.citation is not None:
                render_citation_details(out, f, indent="    ")
            elif f.rationale:
                _print_indented(out, f.rationale, indent="    ")
            if f.suggestion and f.suggestion.rewrite:
                out.console.print(f"    [dim]Suggested rewrite:[/dim] {escape(f.suggestion.rewrite)}")
            if f.fact and f.fact.url:
                out.console.print(f"    [dim]{escape(f.fact.url)}[/dim]")
            if f.failure is not None:
                part_hint = f.failure.hint or f.failure.detail or f.failure.code or "failed"
                out.console.print(f"    [yellow]Part of the check failed:[/yellow] {escape(part_hint)}")
    if result.stats is not None and result.stats.sources is not None and result.stats.sources > 0:
        stat_parts = [_count(result.stats.sources, "source")]
        if result.stats.domains is not None and result.stats.domains > 0:
            stat_parts.append(_count(result.stats.domains, "domain"))
        out.console.print(f"\n[dim]{' · '.join(stat_parts)}[/dim]")


def _parse_iso(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        when = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _fmt_date(when: datetime) -> str:
    return f"{when:%b} {when.day}, {when.year}"


def _truncate(text: str, width: int = 60) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= width else text[: width - 1] + "…"


def _count(n: int, unit: str) -> str:
    return f"{n} {unit}" if n == 1 else f"{n} {unit}s"


def _humanize_reset(iso: str | None, *, now: datetime | None = None) -> str:
    when = _parse_iso(iso)
    if when is None:
        return iso or ""
    absolute = _fmt_date(when)

    seconds = (when - (now or datetime.now(timezone.utc))).total_seconds()
    if seconds <= 0:
        return absolute
    minutes, hours, days = seconds / 60, seconds / 3600, seconds / 86400
    if days >= 2:
        relative = _plural(round(days), "day")
    elif hours >= 36:
        relative = "tomorrow"
    elif hours >= 1:
        relative = _plural(round(hours), "hour")
    elif minutes >= 1:
        relative = _plural(round(minutes), "minute")
    else:
        relative = "in under a minute"
    return f"{relative} ({absolute})"


def _plural(n: int, unit: str) -> str:
    return f"in {n} {unit}" if n == 1 else f"in {n} {unit}s"


def render_usage(out: Output, u: Usage) -> None:
    if out.json_mode:
        out.emit_json(_model_json(u))
        return
    _plan = u.plan_label or u.plan or "—"
    out.console.print(f"[bold]Lenz usage[/bold]  [dim]({_plan} plan)[/dim]")
    if _has_credit_pool(u):
        c = u.credits
        detail = f"{c.used} / {c.total} quota"
        if c.extra:
            detail += f" + {c.extra} extra"
        non_zero_costs = [v for v in u.costs.values() if v]
        if not non_zero_costs or all(v == 1 for v in non_zero_costs):
            detail += " · 1 check each"
        out.console.print(f"  [bold]{_count(c.remaining, 'check')} left[/bold]  [dim]({detail})[/dim]")
    ex = u.extract
    label = f"{'Extract:':<9}"
    if ex.unlimited:
        out.console.print(f"  {label} [dim]unlimited[/dim]")
    else:
        out.console.print(
            f"  {label} {ex.calls_today} / {ex.daily_limit} today  "
            "[dim](1 check when statements are found; 0 if empty or cached)[/dim]"
        )
    resets_at = u.credits.resets_at
    if resets_at:
        out.console.print(f"  [dim]Checks reset {_humanize_reset(resets_at)}[/dim]")


def _has_credit_pool(u: Usage) -> bool:
    c = u.credits
    return bool(c.total or c.remaining or c.used or c.extra or u.costs)


def render_config(out: Output, payload: dict[str, Any]) -> None:
    if out.json_mode:
        out.emit_json(payload)
        return
    out.console.print("[bold]Lenz CLI config[/bold]")
    out.console.print(f"  API key:     {payload['api_key']}  [dim](source: {payload['key_source']})[/dim]")
    out.console.print(f"  Base URL:    {payload['base_url']}")
    out.console.print(f"  Config file: {payload['config_file']}")
