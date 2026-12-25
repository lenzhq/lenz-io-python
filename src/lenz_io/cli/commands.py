"""The thin verbs — each one resolves input, calls a single SDK method, and
renders. All error/exit handling lives in :func:`._run.execute`; ``verify``
(the only stateful lifecycle) lives in :mod:`.verify`.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

import typer

from lenz_io import Lenz
from lenz_io._core import _is_bare_url, _validate_review_context
from lenz_io.errors import LenzError, LenzUsageError, LenzVerificationNotReadyError

from ._run import execute, parse_source_file_args, read_text_arg
from .config import ENV_API_KEY, clear_api_key, config_path, mask_key, save_api_key
from .context import CLIState
from .errors import CLIError
from .render import (
    deprecation_notice,
    render_assess,
    render_check,
    render_config,
    render_extract,
    render_task_status,
    render_usage,
    render_verification_full,
)
from .review import _is_binary_document


def _is_existing_binary_file(text: str | None) -> bool:
    """Return True if *text* names an existing binary document, image, or audio file on disk.

    Catches ``OSError`` (such as ``ENAMETOOLONG`` when *text* is a long literal
    paragraph that happens to end in ``.pdf``) so literal text falls through to
    ``read_text_arg``.
    """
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
            ".mp3, .m4a, .wav, .ogg, .webm) to extract claims from ('-' or pipe = stdin)."
        ),
    ),
    focus: str = typer.Option(
        "",
        "--focus",
        help='Narrow to the claims that matter, e.g. "market size and competitors".',
    ),
    language: str = typer.Option(
        None,
        "--language",
        metavar="CODE",
        help=(
            "Write the claims in this language (ISO 639-1, e.g. de), or 'auto' for the input's own. "
            "Default English for text, 'auto' for files."
        ),
    ),
    # ``Optional`` rather than ``bool | None``: typer evaluates the
    # annotation at runtime, and the CLI still runs on Python 3.9.
    locate: Optional[bool] = typer.Option(  # noqa: UP045
        None,
        "--locate/--no-locate",
        help="Keep only the claims traced back to the input, with where it makes each. Default: server decides (off).",
    ),
    start_page: Optional[int] = typer.Option(  # noqa: UP045
        None,
        "--start-page",
        metavar="PAGE",
        min=1,
        max=300,
        help="First PDF page to extract claims from (1-indexed, inclusive; PDF files only).",
    ),
    end_page: Optional[int] = typer.Option(  # noqa: UP045
        None,
        "--end-page",
        metavar="PAGE",
        min=1,
        max=300,
        help="Last PDF page to extract claims from (1-indexed, inclusive; PDF files only).",
    ),
    context: Optional[str] = typer.Option(  # noqa: UP045
        None,
        "--context",
        metavar="TEXT",
        help="Surrounding text for disambiguation only (1-1,500 chars; text inputs only, not URLs or files).",
    ),
) -> None:
    """Pull verifiable factual statements out of text or document files. Needs a key; 1 check per call that
    returns statements (0 when none are found or the result is cached), up to 1000 calls a day."""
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
                    fix="Pass a non-empty document or image file (.docx, .pdf, .png, .jpg, .webp).",
                    exit_code=2,
                )
            with out.working("Extracting claims…"):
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
        with out.working("Extracting claims…"):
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
        help="Verifier to run: fact | citation. math and logic are deprecated here; use lenz review --verifier.",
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
    review_id: Optional[str] = typer.Option(  # noqa: UP045
        None,
        "--review-id",
        metavar="REVIEW_ID",
        help="Deprecated: use lenz review --continue REVIEW_ID. Checks in the context of an earlier review.",
    ),
    review_index: Optional[list[int]] = typer.Option(  # noqa: B008, UP045
        None,
        "--review-index",
        metavar="N",
        min=0,
        help=(
            "Deprecated: use lenz review --continue REVIEW_ID --item-id ITEM_ID. With --review-id: the review's "
            "statement N (0-based). Repeatable; pairs with statements in order."
        ),
    ),
    timeout: float = typer.Option(180.0, "--timeout", help="Max seconds to wait."),
) -> None:
    """Run a verifier (fact or citation) on 1-20 statements. Needs a key.

    Costs 1 check per statement, whether or not an issue is found (cached answers, unchecked citations and
    failed items cost 0). For math and logic, use lenz review --verifier math or --verifier logic.
    """
    state: CLIState = ctx.obj
    out = state.output

    def work(client: Lenz) -> None:
        v_norm = verifier.strip().lower()
        indices = list(review_index or [])
        if review_id is not None and (not review_id.strip() or len(review_id.strip()) > 64):
            raise CLIError(
                "--review-id must be a non-empty string of at most 64 characters.",
                code="invalid_usage",
                exit_code=2,
            )
        if indices and review_id is None:
            raise CLIError("--review-index needs --review-id.", code="invalid_usage", exit_code=2)
        if exclude_source and v_norm != "fact":
            raise CLIError("--exclude-sources works with --verifier fact only.", code="invalid_usage", exit_code=2)
        if review_id is not None and (context is not None or exclude_source or source_file):
            raise CLIError(
                "--review-id reuses the review's context and sources; "
                "drop --context, --exclude-sources and --source-file.",
                code="invalid_usage",
                exit_code=2,
            )
        raw_items: list[str | None] = list(statement or [])
        if not raw_items and indices:
            # The review already holds the statement text.
            raw_items = [None] * len(indices)
        elif not raw_items:
            raw_items = [read_text_arg(None)]
        elif len(raw_items) == 1 and raw_items[0] == "-":
            raw_items = [read_text_arg("-")]
        if indices and len(indices) != len(raw_items):
            raise CLIError(
                f"Got {len(raw_items)} statements and {len(indices)} --review-index values; "
                "pass one index per statement.",
                code="invalid_usage",
                exit_code=2,
            )
        items_payload: list[dict[str, Any]] = []
        for pos, s in enumerate(raw_items):
            item_dict: dict[str, Any] = {}
            if s is not None:
                item_dict["statement"] = s
            if indices:
                item_dict["review_index"] = indices[pos]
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
        if review_id:
            options["review_id"] = review_id
        with out.working(f"Checking ({v_norm})…"):
            if v_norm in ("fact", "citation"):
                result = client.check_and_wait(
                    verifier=v_norm,
                    items=items_payload,
                    timeout=timeout,
                    **options,
                )
            else:
                result = client.check(
                    verifier=v_norm,
                    items=items_payload,
                    timeout=timeout,
                    **options,
                )
        render_check(out, result)

    execute(state, needs_key=True, work=work)


def assess(
    ctx: typer.Context,
    claim: list[str] = typer.Argument(  # noqa: B008 — typer declares defaults this way
        None,
        help="Claim to assess ('-' or pipe = stdin). Several claims = one call, one verdict per claim (up to 20).",
    ),
) -> None:
    """Legacy: a fast verdict on 1-20 claims (prefer `lenz check`). Needs a key; 1 check per claim."""
    state: CLIState = ctx.obj
    out = state.output
    deprecation_notice(out, "assess")

    def work(client: Lenz) -> None:
        items = list(claim or [])
        if len(items) > 1:
            # Several positionals → the list form: one row per claim, in
            # order, from a single call.
            with out.working(f"Checking {len(items)} statements…"):
                result = client.assess(claims=items)
        else:
            payload = read_text_arg(items[0] if items else None)
            with out.working("Checking…"):
                result = client.assess(claim=payload)
        render_assess(out, result)

    execute(state, needs_key=True, work=work)


def status(
    ctx: typer.Context,
    task_id: str = typer.Argument(..., help="The task_id from `lenz verify` (e.g. a `--detach` submission)."),
) -> None:
    """Check a verify task's status, non-interactively (a single, non-blocking poll). Needs a key."""
    state: CLIState = ctx.obj
    out = state.output

    def work(client: Lenz) -> None:
        try:
            with out.working("Checking status…"):
                st = client.get_status(task_id)
        except LenzError as exc:
            if exc.status_code == 404:
                raise CLIError(
                    f"No live task found for {task_id!r}. Tasks expire ~10 min after they finish — "
                    "if it completed, view the report with `lenz show <verification_id>` "
                    "(the 8-char id printed when it finished).",
                    code="not_found",
                    status=404,
                ) from None
            raise
        render_task_status(out, st, task_id=task_id)

    execute(state, needs_key=True, work=work)


def show(
    ctx: typer.Context,
    verification_id: str = typer.Argument(..., help="The 8-char verification_id (from verify/assess output)."),
    concise: bool = typer.Option(False, "--concise", "-c", help="Compact view (verdict + summary + sources only)."),
) -> None:
    """Show the full report for a past verification — sources, warnings, and the panel audit. Needs a key."""
    state: CLIState = ctx.obj
    out = state.output

    def work(client: Lenz) -> None:
        try:
            with out.working("Fetching report…"):
                v = client.verifications.get(verification_id)
        except LenzVerificationNotReadyError as exc:
            # A task_id whose run has no result yet. The server's hint names a
            # raw endpoint; on the command line the next step is `lenz status`.
            state_text = "waiting for input" if exc.status == "needs_input" else "still running"
            raise CLIError(
                f"Check {verification_id!r} has no report yet: it is {state_text}.",
                code="not_ready",
                status=409,
                fix=f"Run: lenz status {verification_id}",
            ) from None
        except LenzError as exc:
            if exc.status_code == 404:
                raise CLIError(
                    f"No verification found for id {verification_id!r}. A verification_id is the "
                    "8-character id from a completed `verify`/`assess` — not a task_id. "
                    "If you have a task_id, check its progress with `lenz status <task_id>`.",
                    code="not_found",
                    status=404,
                ) from None
            raise
        render_verification_full(out, v, concise=concise)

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
    """Store an API key locally. Paste it, or pass it via `--api-key` / `LENZ_API_KEY`.

    With no key, opens the web dashboard so you can create one (key creation
    stays on the web — the CLI never creates accounts).
    """
    state: CLIState = ctx.obj
    out = state.output
    url = _dashboard_url(state.base_url)

    key = state.api_key.strip() if state.key_source in ("flag", "env") else ""

    # json mode can't prompt — point the caller at the dashboard and stop.
    if not key and out.json_mode:
        out.emit_json({"status": "no_key", "dashboard": url})
        raise SystemExit(0)

    if not key:
        # Show the dashboard URL up front (once) so the user knows where keys
        # come from before deciding — works over SSH/headless too, since they
        # can copy it even if the browser never launches.
        out.note(f"Create a key at {url}")
        key = typer.prompt(
            "Paste your Lenz API key (or press Enter to open that page)",
            default="",
            hide_input=True,
            show_default=False,
        ).strip()

    # No key yet: open the dashboard and KEEP this command open so the user
    # pastes the new key in one go instead of re-running `lenz login`.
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
    """Remove the locally stored API key (undoes `lenz login`).

    Only clears the key saved on disk — a key supplied via `LENZ_API_KEY` or
    `--api-key` lives in your environment, so it's flagged but left untouched.
    """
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
    command: str = typer.Argument(None, help="Show help for this command (e.g. `lenz help verify`)."),
) -> None:
    """Show help for lenz, or for a specific command."""
    # ctx.parent is the top-level group context; its command is the Typer group.
    # It is always present when `help` runs as a subcommand (guarded for typing).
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
        # context_class avoids importing click directly (Typer vendors it).
        # info_name is just the command — Click prepends the parent's "lenz".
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
