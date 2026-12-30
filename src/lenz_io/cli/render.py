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

from lenz_io.models import Check, ExtractedClaims, RunWarning, Usage

#: Colors for the unified ``2027-02-01`` 5-verdict scale + ``Not checked``.
_VERDICT_COLOR = {
    "Supported": "green",
    "Partly supported": "yellow",
    "Insufficient evidence": "yellow",
    "Partly contradicted": "dark_orange3",
    "Contradicted": "red",
    "Not checked": "grey62",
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
            out.console.print(f"  {i}. {stmt}")
            _render_positions(out, result, stmt, indent="     ")
    elif statements:
        out.console.print(f"[bold]Statement:[/bold] {statements[0]}")
        _render_positions(out, result, statements[0], indent="  ")
    elif result.status == "no_match":
        out.console.print("[dim]No statements matched the focus.[/dim]")
        return
    else:
        out.console.print("[dim]No checkable statement found in that text.[/dim]")
        return

    if result.language:
        out.console.print(f"[dim]Language: {result.language}[/dim]")

    if len(statements) == 1:
        out.console.print(f'\n[dim]Check it:[/dim] lenz check "{statements[0]}"')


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
            out.console.print(f"[{color}]{f.verdict or '?'}[/{color}] ({detail}) — {stmt}")
            if f.rationale:
                out.console.print(f"    {f.rationale}", markup=False, highlight=False)
            if f.suggestion and f.suggestion.rewrite:
                out.console.print(f"    [dim]Suggested rewrite:[/dim] {escape(f.suggestion.rewrite)}")
            if f.fact and f.fact.url:
                out.console.print(f"    [dim]{escape(f.fact.url)}[/dim]")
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
