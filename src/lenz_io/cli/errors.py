"""Error mapping — turns handled failures into either friendly stderr text or the
``--json`` error payload ``{"error": {"code", "message", "status"}}``."""

from __future__ import annotations

from typing import Any

from lenz_io.errors import (
    LenzAuthError,
    LenzError,
    LenzGoneError,
    LenzPipelineError,
    LenzQuotaExceededError,
    LenzRateLimitError,
    LenzTimeoutError,
    LenzValidationError,
)

from .config import ConfigError


class CLIError(Exception):
    """A CLI-layer error carrying a machine ``code`` and an ``exit_code``."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "cli_error",
        status: int = 0,
        fix: str = "",
        exit_code: int = 1,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.fix = fix
        self.exit_code = exit_code


_CODE_BY_TYPE: tuple[tuple[type[LenzError], str], ...] = (
    (LenzAuthError, "unauthorized"),
    (LenzQuotaExceededError, "no_credits"),
    (LenzRateLimitError, "rate_limited"),
    (LenzValidationError, "invalid_request"),
    (LenzTimeoutError, "timeout"),
    (LenzPipelineError, "pipeline_failed"),
    (LenzGoneError, "gone"),
)


def _code_for_error(exc: LenzError) -> str:
    for cls, code in _CODE_BY_TYPE:
        if isinstance(exc, cls):
            return code
    return "api_error"


def no_api_key_error() -> CLIError:
    return CLIError(
        "No API key found. Run `lenz login` to add one (free), or set LENZ_API_KEY.",
        code="no_api_key",
        fix="Run: lenz login",
        exit_code=1,
    )


def to_payload(exc: Exception) -> dict[str, Any]:
    """Normalize any handled error into the locked ``--json`` error shape."""
    upgrade_url = ""
    if isinstance(exc, CLIError):
        code, message, status, fix = exc.code, exc.message, exc.status, exc.fix
    elif isinstance(exc, LenzQuotaExceededError):
        code = "no_credits"
        message = exc.message or str(exc)
        status = exc.status_code
        fix = exc.fix
        upgrade_url = exc.upgrade_url
    elif isinstance(exc, LenzError):
        code = _code_for_error(exc)
        if getattr(exc, "code", "") == "page_unreadable":
            code = "page_unreadable"
        message = exc.message or str(exc)
        status = exc.status_code
        fix = exc.fix
    elif isinstance(exc, ConfigError):
        code, message, status, fix = "bad_config", str(exc), 0, "Fix or delete the config file."
    else:
        code, message, status, fix = "error", str(exc), 0, ""
    err: dict[str, Any] = {"code": code, "message": message, "status": status}
    if fix:
        err["fix"] = fix
    if upgrade_url:
        err["upgrade_url"] = upgrade_url
    return {"error": err}


def exit_code_for(exc: Exception) -> int:
    return exc.exit_code if isinstance(exc, CLIError) else 1


def friendly_text(exc: Exception) -> str:
    """A single human-readable block for stderr (pretty mode)."""
    message = getattr(exc, "message", None) or str(exc)
    fix = getattr(exc, "fix", "")
    if isinstance(exc, LenzQuotaExceededError):
        if not fix:
            fix = "Top up or upgrade at https://lenz.io/plans."
        if exc.upgrade_url and exc.upgrade_url not in fix:
            fix = f"{fix} See {exc.upgrade_url}"
    elif isinstance(exc, LenzAuthError) and not fix:
        fix = "Run `lenz login` or check your API key."
    return f"{message}\n  Fix: {fix}" if fix else message
