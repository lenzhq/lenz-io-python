"""Canonical CLI commands — extract, check, usage, login, logout, config, help."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

import typer

from lenz_io import Lenz
from lenz_io._core import CHECK_ITEMS_MAX, _is_bare_url, _validate_review_context
from lenz_io.errors import LenzUsageError

from ._run import execute, parse_source_file_args, read_text_arg
from .config import ENV_API_KEY, clear_api_key, config_path, mask_key, save_api_key
from .context import CLIState
from .errors import CLIError
from .render import render_check, render_config, render_extract, render_usage
from .review import _is_binary_document


def _is_existing_binary_file(text: str | None) -> bool:
    if text is None or not _is_binary_document(text):
        return False
    try:
        return Path(text).is_file()
    except OSError:
        return False


def extract(
    ctx: typer.Context,
    text: str = typer.Argument(
        None,
        help=(
            "Text, document, image, or audio file (.docx, .pdf, .png, .jpg, .webp, "
            ".mp3, .m4a, .wav, .ogg, .webm) to extract statements from ('-' or pipe = stdin)."
        ),
    ),
    focus: str = typer.Option(
        "",
        "--focus",
        help='Narrow to the statements that matter, e.g. "market size and competitors".',
    ),
    language: str = typer.Option(
        None,
        "--language",
        metavar="CODE",
        help=(
            "Write statements in this language (ISO 639-1, e.g. de), or 'auto' for the input's own. "
            "Default English for text, 'auto' for files."
        ),
    ),
    locate: Optional[bool] = typer.Option(  # noqa: UP045
        None,
        "--locate/--no-locate",
        help="Keep only statements traced back to the input, with where it makes each. Default: server decides (off).",
    ),
    start_page: Optional[int] = typer.Option(  # noqa: UP045
        None,
        "--start-page",
        metavar="PAGE",
        min=1,
        max=300,
        help="First PDF page to extract from (1-indexed, inclusive; PDF files only).",
    ),
    end_page: Optional[int] = typer.Option(  # noqa: UP045
        None,
        "--end-page",
        metavar="PAGE",
        min=1,
        max=300,
        help="Last PDF page to extract from (1-indexed, inclusive; PDF files only).",
    ),
    context: Optional[str] = typer.Option(  # noqa: UP045
        None,
        "--context",
        metavar="TEXT",
        help="Surrounding text for disambiguation only (1-1,500 chars; text inputs only, not URLs or files).",
    ),
) -> None:
    """Pull verifiable factual statements out of text or document files. Needs a key; 1 check per uncached call that
    returns statements (0 when empty or cached), up to 1,000 calls a day."""
    state: CLIState = ctx.obj
    out = state.output

    def work(client: Lenz) -> None:
        if start_page is not None and end_page is not None and start_page > end_page:
            raise CLIError("--start-page must be less than or equal to --end-page.", code="invalid_usage", exit_code=2)
        if _is_existing_binary_file(text):
            if context is not None:
                raise CLIError("--context is not supported for file uploads.", code="invalid_usage", exit_code=2)
            assert text is not None
            path = Path(text)
            if (start_page is not None or end_page is not None) and path.suffix.lower() != ".pdf":
                raise CLIError(
                    "--start-page and --end-page are only supported for local PDF (.pdf) files.",
                    code="invalid_usage",
                    exit_code=2,
                )
            if path.stat().st_size == 0:
                raise CLIError(
                    f"File is empty: {text}",
                    code="no_input",
                    fix="Pass a non-empty document, image, or audio file.",
                    exit_code=2,
                )
            with out.working("Extracting statements…"):
                result = client.extract_file(
                    path,
                    language=(language or "").strip().lower(),
                    focus=focus or "",
                    locate=locate,
                    start_page=start_page,
                    end_page=end_page,
                )
            render_extract(out, result)
            return

        if start_page is not None or end_page is not None:
            if text and _is_binary_document(text) and text.lower().endswith(".pdf"):
                raise CLIError(f"No such file: {text}", code="no_input", exit_code=2)
            raise CLIError(
                "--start-page and --end-page are only supported for local PDF (.pdf) files.",
                code="invalid_usage",
                exit_code=2,
            )

        payload = read_text_arg(text)
        if context is not None and _is_bare_url(payload):
            raise CLIError("--context is not supported for URL inputs.", code="invalid_usage", exit_code=2)
        extract_kw: dict[str, Any] = {}
        if context is not None:
            try:
                _validate_review_context(context)
            except LenzUsageError as exc:
                raise CLIError(str(exc), code="invalid_usage", exit_code=2) from None
            extract_kw["context"] = context
        with out.working("Extracting statements…"):
            result = client.extract(
                text=payload,
                language=(language or "").strip().lower(),
                focus=focus,
                locate=locate,
                **extract_kw,
            )
        render_extract(out, result)

    execute(state, needs_key=True, work=work)


def check(
    ctx: typer.Context,
    statement: list[str] = typer.Argument(  # noqa: B008
        None,
        help="Statement(s) to check ('-' or pipe = stdin, up to 20 per call).",
    ),
    verifier: str = typer.Option(
        "fact",
        "--verifier",
        help="Verifier to run: fact | citation. For math, visual, logic, or reference, use `lenz review --verifier`.",
    ),
    url: Optional[str] = typer.Option(  # noqa: UP045
        None,
        "--url",
        help="Cited URL when --verifier citation is used.",
    ),
    doi: Optional[str] = typer.Option(  # noqa: UP045
        None,
        "--doi",
        help="Cited DOI when --verifier citation is used.",
    ),
    context: Optional[str] = typer.Option(  # noqa: UP045
        None,
        "--context",
        metavar="TEXT",
        help="Surrounding text that helps read the statements (not checked itself).",
    ),
    exclude_source: Optional[list[str]] = typer.Option(  # noqa: B008, UP045
        None,
        "--exclude-sources",
        metavar="URL|DOI|DOMAIN",
        help="Leave this source out of the research (--verifier fact only). Repeatable.",
    ),
    source_file: Optional[list[str]] = typer.Option(  # noqa: B008, UP045
        None,
        "--source-file",
        "--supplied-source",
        metavar="[META:]PATH",
        help="Supplied source document to check against. Repeatable.",
    ),
    timeout: float = typer.Option(180.0, "--timeout", help="Max seconds to wait."),
) -> None:
    """Run a verifier (fact or citation) on 1-20 statements. Needs a key.

    Costs 1 check per statement (cached answers, unchecked citations, and failed items cost 0).
    Exits 0 when the check completes (including when findings are surfaced; inspect `--json`
    `result` / `findings[].triage` to gate CI), 1 on API/auth errors, and 2 on invalid usage.
    For math, visual, logic, or reference checks, use `lenz review --verifier`.
    """
    state: CLIState = ctx.obj
    out = state.output

    def work(client: Lenz) -> None:
        v_norm = verifier.strip().lower()
        if v_norm not in ("fact", "citation"):
            raise CLIError(
                f"Unsupported verifier {verifier!r} for `lenz check`; use 'fact' or 'citation' "
                "(for math, visual, logic, or reference, use `lenz review --verifier`).",
                code="invalid_usage",
                exit_code=2,
            )
        if exclude_source and v_norm != "fact":
            raise CLIError("--exclude-sources works with --verifier fact only.", code="invalid_usage", exit_code=2)
        raw_items: list[str] = list(statement or [])
        if not raw_items:
            raw_items = [read_text_arg(None)]
        elif len(raw_items) == 1 and raw_items[0] == "-":
            raw_items = [read_text_arg("-")]
        if len(raw_items) > CHECK_ITEMS_MAX:
            raise CLIError(
                f"`lenz check` accepts at most {CHECK_ITEMS_MAX} statements per call (got {len(raw_items)}).",
                code="invalid_usage",
                exit_code=2,
            )
        items_payload: list[dict[str, Any]] = []
        for s in raw_items:
            item_dict: dict[str, Any] = {"statement": s}
            if url:
                item_dict["url"] = url
            if doi:
                item_dict["doi"] = doi
            items_payload.append(item_dict)
        options: dict[str, Any] = {}
        if context is not None:
            options["context"] = context
        if exclude_source:
            options["exclude_sources"] = list(exclude_source)
        sources = parse_source_file_args(source_file)
        if sources is not None:
            options["supplied_sources"] = sources
        with out.working(f"Checking ({v_norm})…"):
            result = client.check_and_wait(
                verifier=v_norm,
                items=items_payload,
                timeout=timeout,
                **options,
            )
        render_check(out, result)

    execute(state, needs_key=True, work=work)


def usage(ctx: typer.Context) -> None:
    """Show this key's account usage — plan, checks left, and today's extract calls. Needs a key."""
    state: CLIState = ctx.obj
    out = state.output

    def work(client: Lenz) -> None:
        with out.working("Fetching usage…"):
            result = client.usage()
        render_usage(out, result)

    execute(state, needs_key=True, work=work)


def _dashboard_url(base_url: str) -> str:
    parts = urlsplit(base_url)
    return urlunsplit((parts.scheme, parts.netloc, "/api-credentials", "", ""))


def login(ctx: typer.Context) -> None:
    """Store an API key locally. Paste it, or pass it via `--api-key` / `LENZ_API_KEY`."""
    state: CLIState = ctx.obj
    out = state.output
    url = _dashboard_url(state.base_url)

    key = state.api_key.strip() if state.key_source in ("flag", "env") else ""

    if not key and out.json_mode:
        out.emit_json({"status": "no_key", "dashboard": url})
        raise SystemExit(0)

    if not key:
        out.note(f"Create a key at {url}")
        key = typer.prompt(
            "Paste your Lenz API key (or press Enter to open that page)",
            default="",
            hide_input=True,
            show_default=False,
        ).strip()

    if not key:
        try:
            typer.launch(url)
        except Exception:
            pass
        key = typer.prompt(
            "Opened your browser — paste the key here when ready (or Enter to cancel)",
            default="",
            hide_input=True,
            show_default=False,
        ).strip()

    if not key:
        out.note("No key saved.")
        raise SystemExit(0)

    try:
        path = save_api_key(key)
    except OSError as exc:
        out.error({"error": {"code": "write_failed", "message": str(exc), "status": 0}}, f"Could not save key: {exc}")
        raise SystemExit(1) from None

    if out.json_mode:
        out.emit_json({"status": "ok", "config_file": str(path)})
    else:
        out.console.print(f"[green]✓[/green] Saved API key to {path}")


def logout(ctx: typer.Context) -> None:
    """Remove the locally stored API key (undoes `lenz login`)."""
    state: CLIState = ctx.obj
    out = state.output
    had_key = clear_api_key()
    env_shadow = bool((os.environ.get(ENV_API_KEY) or "").strip())

    if out.json_mode:
        out.emit_json({"status": "logged_out" if had_key else "no_key", "env_key_present": env_shadow})
    else:
        out.console.print("[green]✓[/green] Cleared the saved API key." if had_key else "No saved API key to clear.")
        if env_shadow:
            out.note(f"Note: {ENV_API_KEY} is still set in your environment — it'll still be used.")


def help_command(
    ctx: typer.Context,
    command: str = typer.Argument(None, help="Show help for this command (e.g. `lenz help review`)."),
) -> None:
    """Show help for lenz, or for a specific command."""
    group_ctx = ctx.parent
    if group_ctx is None:
        typer.echo(ctx.get_help())
        raise typer.Exit()
    group = group_ctx.command
    if command:
        sub = group.get_command(group_ctx, command)  # type: ignore[attr-defined]
        if sub is None:
            typer.echo(f"No such command: {command!r}. Run `lenz help` to list commands.", err=True)
            raise typer.Exit(2)
        sub_ctx = sub.context_class(sub, info_name=command, parent=group_ctx)
        typer.echo(sub.get_help(sub_ctx))
    else:
        typer.echo(group_ctx.get_help())
    raise typer.Exit()


def config_status(ctx: typer.Context) -> None:
    """Show which key is in use (flag/env/file), the base URL, and the config path."""
    state: CLIState = ctx.obj
    render_config(
        state.output,
        {
            "key_source": state.key_source,
            "api_key": mask_key(state.api_key),
            "base_url": state.base_url,
            "config_file": str(config_path()),
        },
    )
