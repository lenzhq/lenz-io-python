"""Typed exception hierarchy for the Lenz SDK.

All HTTP error responses funnel through ``map_response_to_error`` which is
table-driven: one place to update when the API adds new error contracts.

Every exception carries a ``request_id`` (the ``X-Request-ID`` value from
the response headers) so customers can quote it on support tickets.

Error messages follow the Tier 2 Rust-style format:

    Cause:  {what went wrong}
    Fix:    {what to do about it}
    Docs:   https://lenz.io/docs/{topic}
    Request ID: {id}
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any, Literal, get_args

if TYPE_CHECKING:
    from pydantic import ValidationError

    from .models import Check, ReviewFull


class ResponseHeaders(Mapping[str, str]):
    """The headers of the response an error or result was read from: a read-only
    mapping whose lookups ignore case (``exc.headers["retry-after"]`` and
    ``exc.headers["Retry-After"]`` are the same). Empty when there was no
    response."""

    __slots__ = ("_items",)

    def __init__(self, headers: Mapping[str, str] | None = None) -> None:
        items: dict[str, tuple[str, str]] = {}
        for name, value in (headers or {}).items():
            items[str(name).lower()] = (str(name), str(value))
        self._items = items

    def __getitem__(self, name: str) -> str:
        return self._items[name.lower()][1] if isinstance(name, str) else self._items[name][1]

    def __iter__(self) -> Iterator[str]:
        return (name for name, _ in self._items.values())

    def __len__(self) -> int:
        return len(self._items)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name.lower() in self._items

    def __repr__(self) -> str:
        return f"ResponseHeaders({dict(self.items())!r})"

    def __reduce__(self) -> tuple[Any, ...]:
        return (ResponseHeaders, (dict(self.items()),))


_NO_HEADERS = ResponseHeaders()


class LenzError(Exception):
    """Base class for every error raised by the SDK.

    Fields:
      * ``message``        — short human description
      * ``cause``          — why the server returned the error
      * ``fix``            — what to do next
      * ``doc_url``        — deep link to the relevant docs page
      * ``request_id``     — ``X-Request-ID`` header value; quote on support tickets
      * ``status_code``    — HTTP status code (0 for client-side errors)
      * ``code``           — the server's machine-readable error code (``""`` when absent)
      * ``body``           — parsed JSON response body as sent
      * ``headers``        — case-insensitive response headers (:class:`ResponseHeaders`)
      * ``served_version`` — the ``X-Lenz-API-Version`` header value, or ``None``
      * ``retryable``      — whether sending the same request again can succeed
      * ``idempotency_key``— the ``Idempotency-Key`` sent on the failed request, or ``None``
    """

    retryable: bool | None
    headers: Mapping[str, str] = _NO_HEADERS
    served_version: str | None = None
    idempotency_key: str | None = None

    def __init__(
        self,
        *,
        message: str = "",
        cause: str = "",
        fix: str = "",
        doc_url: str = "",
        request_id: str = "",
        status_code: int = 0,
        code: str = "",
        body: dict[str, Any] | None = None,
        **extra: Any,
    ) -> None:
        Exception.__init__(self, message or self.__class__.__name__)
        self.message = message
        self.cause = cause
        self.fix = fix
        self.doc_url = doc_url
        self.request_id = request_id
        self.status_code = status_code
        self.code = code
        self.body = body
        self.retryable = self._derived_retryable()
        for k, v in extra.items():
            setattr(self, k, v)

    def _derived_retryable(self) -> bool | None:
        status = self.status_code
        if status == 429 or 500 <= status < 600:
            return True
        if status == 409 and _resendable_409(self):
            return True
        if 400 <= status < 500:
            return False
        return None

    def __reduce__(self) -> tuple[Any, ...]:
        return (_rebuild_error, (type(self), self.args, dict(self.__dict__)))

    def __str__(self) -> str:  # pragma: no cover - trivial
        lines = [self.message or self.__class__.__name__]
        if self.cause:
            lines.append(f"  Cause:  {self.cause}")
        if self.fix:
            lines.append(f"  Fix:    {self.fix}")
        if self.doc_url:
            lines.append(f"  Docs:   {self.doc_url}")
        if self.request_id:
            lines.append(f"  Request ID: {self.request_id}")
        return "\n".join(lines)


def _rebuild_error(cls: type[LenzError], args: tuple[Any, ...], state: dict[str, Any]) -> LenzError:
    err = cls.__new__(cls)
    Exception.__init__(err, *args)
    err.__dict__.update(state)
    return err


_RESENDABLE_409_CODES = ("idempotency_conflict",)


def _resendable_409(err: LenzError) -> bool:
    sent = err.body.get("code") if isinstance(err.body, dict) else None
    return err.code in _RESENDABLE_409_CODES or sent in _RESENDABLE_409_CODES


class LenzAuthError(LenzError):
    """401 / 403 — the credential is missing, invalid, expired, or revoked."""


class LenzInvalidKeyError(LenzAuthError):
    """The API key cannot be sent as a bearer token (contains whitespace, control,
    or non-ASCII characters). Raised before any request."""


class LenzMissingKeyError(LenzAuthError):
    """No API key is configured, and the call requires authentication. Raised before
    any request."""


class LenzQuotaExceededError(LenzError):
    """402 — out of check balance, or plan does not cover this call.

    Fields set from the response body:
      * ``upgrade_url``    — link to plans/top-up page
      * ``remaining``      — usable capacity left, or ``None`` when omitted
      * ``resets_at``      — ISO-8601 timestamp of the next monthly reset, or ``None``
      * ``requested``      — units requested, or ``None``
      * ``credit_balance`` — checks left in the account's pool (``credits_remaining`` on wire)
      * ``cost``           — checks the rejected call would have taken, or ``None``
    """

    upgrade_url: str = ""
    remaining: int | None = None
    resets_at: str | None = None
    requested: int | None = None
    credit_balance: int | None = None
    cost: int | None = None


class LenzValidationError(LenzError):
    """422 — request body failed schema validation.

    ``errors`` is a list of per-field error dicts: ``[{"loc": [...], "msg": "...", "type": "..."}]``.
    """

    errors: list[dict[str, Any]] = []  # noqa: RUF012 — overridden per-instance


class LenzRateLimitError(LenzError):
    """429 — rate limited.

    * ``retry_after``      — seconds until the next allowed call
    * ``limit``            — cap that was hit, when stated
    * ``reset_in_seconds`` — reset interval in seconds, when stated
    * ``upgrade_url``      — link to plans page, when stated
    """

    retry_after: int = 0
    limit: int | None = None
    reset_in_seconds: int | None = None
    upgrade_url: str = ""


class LenzAPIError(LenzError):
    """500 / 502 / 503 / 504 / catch-all for unexpected server errors."""

    retry_after: int | None = None

    def _derived_retryable(self) -> bool | None:
        return None if self.status_code == 0 else True


class LenzInvalidResponseError(LenzAPIError, json.JSONDecodeError):
    """An answer below 400 that is not the API's expected JSON object (non-JSON,
    empty body, non-object JSON, redirect, or unreadable schema fields)."""

    body_text: str = ""

    def _derived_retryable(self) -> bool | None:
        return None


INVALID_BODY_TEXT_MAX = 1000
_FIELDS_LISTED = 5


def _clip(text: str) -> str:
    return text if len(text) <= INVALID_BODY_TEXT_MAX else text[:INVALID_BODY_TEXT_MAX] + "\u2026"


def _path_as_sent(loc: tuple[int | str, ...], body: Any) -> str:
    out = ""
    node = body
    for index, part in enumerate(loc):
        if isinstance(part, int) and isinstance(node, list) and 0 <= part < len(node):
            out, node = f"{out}[{part}]", node[part]
        elif isinstance(part, str) and isinstance(node, dict) and part in node:
            out, node = (f"{out}.{part}" if out else part), node[part]
        else:
            rest = ".".join(str(p) for p in loc[index:])
            return f"{out} ({rest})" if out else rest
    return out or "the body"


def unreadable_fields_error(
    exc: ValidationError,
    *,
    body: dict[str, Any] | None,
    status_code: int,
    headers: Mapping[str, str] | None,
    what: str = "",
    text: str | None = None,
    prefix: tuple[int | str, ...] = (),
) -> LenzInvalidResponseError:
    """Build a :class:`LenzInvalidResponseError` for a JSON object whose fields
    this release cannot read."""
    errors = exc.errors()
    listed = "; ".join(f"{_path_as_sent(prefix + tuple(e['loc']), body)}: {e['msg']}" for e in errors[:_FIELDS_LISTED])
    if len(errors) > _FIELDS_LISTED:
        listed += f"; and {len(errors) - _FIELDS_LISTED} more"
    if text is None:
        text = json.dumps(body, ensure_ascii=False) if body is not None else ""
    response_headers = headers if isinstance(headers, ResponseHeaders) else ResponseHeaders(headers)
    err = LenzInvalidResponseError(
        message=(
            f"{what} with a JSON object this SDK cannot read ({listed or 'unexpected value'})."
            if what
            else f"A JSON object this SDK cannot read ({listed or 'unexpected value'})."
        ),
        cause="A field of the answer does not have the type this release of lenz-io reads.",
        fix=(
            "Upgrade lenz-io (pip install -U lenz-io): the API may send a shape this release does not know. "
            "If it persists on the latest release, check base_url and any proxy, and quote the request id to support."
        ),
        doc_url="https://lenz.io/docs/errors",
        request_id=response_headers.get("X-Request-ID") or "",
        status_code=status_code,
        body=body,
        body_text=_clip(text),
        headers=response_headers,
        served_version=(response_headers.get("X-Lenz-API-Version") or "").strip() or None,
    )
    err.msg = "Expecting a value of the documented type"
    err.doc = text
    err.pos = 0
    err.lineno = 1
    err.colno = 1
    return err


class LenzConnectionError(LenzAPIError):
    """The request never got an answer: connection failure after SDK retries."""

    def _derived_retryable(self) -> bool | None:
        return True


class LenzRequestTimeoutError(LenzConnectionError):
    """One HTTP request got no answer within its timeout, after SDK retries."""


class LenzUpstreamUnavailableError(LenzAPIError):
    """503 with ``code`` ``upstream_unavailable`` or ``capacity``."""

    retry_after: int | None = None


class LenzTimeoutError(LenzError):
    """Base error for ``*_and_wait`` helpers that exceeded their configured timeout."""


class LenzPipelineError(LenzError):
    """Base error for async runs (reviews, checks) that ended failed or cancelled."""

    failure_class: str = ""
    retryable: bool | None = None
    hint: str = ""

    def _derived_retryable(self) -> bool | None:
        return None


class LenzNotFoundError(LenzError):
    """404 — nothing was found under the id or path named by the request."""


class LenzGoneError(LenzError):
    """410 — the resource existed, and its account's retention period removed it."""

    purged_at: str | None = None


class ReviewTimeout(LenzTimeoutError):
    """``review_and_wait`` / ``wait_for_review`` / ``continue_review_and_wait``
    reached its ``timeout`` before the run ended."""

    review_id: str = ""
    run_id: str | None = None
    partial: ReviewFull | None = None


class ReviewFailed(LenzPipelineError):
    """A review or continuation ended ``failed`` or ``cancelled``."""

    review_id: str = ""
    run_id: str | None = None
    error_code: str = ""
    review: ReviewFull | None = None


class CheckTimeout(LenzTimeoutError):
    """``check_and_wait`` reached its ``timeout`` before the check ended."""

    check_id: str = ""
    partial: Check | None = None


class CheckFailed(LenzPipelineError):
    """A check ended ``failed`` or ``cancelled``."""

    check_id: str = ""
    error_code: str = ""
    check: Check | None = None


class LenzWebhookSignatureError(LenzError):
    """``LenzWebhooks.parse`` rejected a payload (bad signature, stale timestamp,
    or malformed body)."""


class LenzApiVersionError(LenzError):
    """A successful response named an API version this SDK does not read.

    Every API response names the version that served it in the
    ``X-Lenz-API-Version`` header. This SDK requests and reads ``2027-02-01``
    only.
    """

    def __init__(
        self,
        *,
        served_version: str | None = None,
        expected_version: str = "",
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.served_version = served_version
        self.expected_version = expected_version

    def _derived_retryable(self) -> bool | None:
        return False


UsageErrorCode = Literal[
    "blank_input",
    "blank_item",
    "empty_list",
    "invalid_page_size",
    "invalid_page",
    "invalid_id",
    "invalid_header",
    "invalid_option",
    "conflicting_input",
    "invalid_argument",
]

USAGE_ERROR_CODES: tuple[UsageErrorCode, ...] = get_args(UsageErrorCode)


class LenzUsageError(ValueError):
    """A call refused before anything was sent because of invalid arguments."""

    code: UsageErrorCode
    param: str | None

    def __init__(
        self, message: str = "", *, code: UsageErrorCode = "invalid_argument", param: str | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.param = param

    def __reduce__(self) -> tuple[Any, ...]:
        return (_usage_error, (str(self.args[0]) if self.args else "", self.code, self.param))


def _usage_error(message: str, code: UsageErrorCode, param: str | None) -> LenzUsageError:
    return LenzUsageError(message, code=code, param=param)


ReviewFailedError = ReviewFailed
ReviewTimeoutError = ReviewTimeout
CheckFailedError = CheckFailed
CheckTimeoutError = CheckTimeout


# ── Mapping table ────────────────────────────────────────────────────────

_DOCS_BASE = "https://lenz.io/docs"

MAX_RETRY_AFTER_SLEEP = 60
UPSTREAM_503_CODES = ("upstream_unavailable", "capacity")
NO_RETRY_429_CODES = ("review_in_flight",)

_STATUS_MAP: dict[int, tuple[type[LenzError], str, str]] = {
    401: (LenzAuthError, "Unauthorized", f"{_DOCS_BASE}/auth"),
    403: (LenzAuthError, "Forbidden", f"{_DOCS_BASE}/auth"),
    402: (LenzQuotaExceededError, "Payment required", f"{_DOCS_BASE}/billing"),
    422: (LenzValidationError, "Validation failed", f"{_DOCS_BASE}/errors/validation"),
    429: (LenzRateLimitError, "Rate limit exceeded", f"{_DOCS_BASE}/rate-limits"),
}

_GONE_410_CODES: dict[str, tuple[type[LenzError], str, str]] = {
    "purged": (LenzGoneError, "Resource removed", f"{_DOCS_BASE}/errors"),
}


def _opt_str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _parse_body(raw: bytes | str | None) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def map_response_to_error(
    status_code: int,
    body: bytes | str | None,
    headers: dict[str, str] | None = None,
) -> LenzError:
    """Translate a canonical ``2027-02-01`` HTTP error response into a typed exception."""
    parsed = _parse_body(body)
    response_headers = ResponseHeaders(headers)
    headers = headers or {}
    request_id = headers.get("X-Request-ID") or headers.get("x-request-id") or ""

    code_raw = parsed.get("code")
    code = code_raw if isinstance(code_raw, str) else ""

    if status_code in _STATUS_MAP:
        cls, default_msg, doc_url = _STATUS_MAP[status_code]
    elif status_code == 404:
        cls, default_msg, doc_url = LenzNotFoundError, f"HTTP {status_code}", f"{_DOCS_BASE}/errors"
    elif status_code == 410 and code in _GONE_410_CODES:
        cls, default_msg, doc_url = _GONE_410_CODES[code]
    elif status_code == 503 and code in UPSTREAM_503_CODES:
        cls, default_msg, doc_url = (
            LenzUpstreamUnavailableError,
            "Service temporarily unavailable",
            f"{_DOCS_BASE}/errors#unavailable",
        )
    elif 500 <= status_code < 600:
        cls, default_msg, doc_url = LenzAPIError, "Server error", f"{_DOCS_BASE}/errors"
    else:
        cls, default_msg, doc_url = LenzError, f"HTTP {status_code}", f"{_DOCS_BASE}/errors"

    detail = parsed.get("detail") or default_msg
    err = cls(
        message=str(detail),
        cause=str(detail),
        fix=_fix_hint_for(status_code),
        doc_url=_opt_str(parsed.get("docs_url")) or doc_url,
        request_id=request_id,
        status_code=status_code,
        code=code,
        body=parsed,
    )
    err.headers = response_headers
    err.served_version = (response_headers.get("X-Lenz-API-Version") or "").strip() or None

    if isinstance(err, LenzGoneError):
        err.purged_at = _opt_str(parsed.get("purged_at")) or None
        err.fix = "Its account's retention period removed it. Any certificate issued for it remains available."

    if isinstance(err, LenzAPIError) and not isinstance(err, LenzUpstreamUnavailableError):
        err.retry_after = _opt_wait(headers.get("Retry-After") or headers.get("retry-after"))

    if isinstance(err, LenzUpstreamUnavailableError):
        stated = _opt_wait(parsed.get("retry_after"))
        if stated is None:
            stated = _opt_wait(parsed.get("retry_after_seconds"))
        if stated is None:
            stated = _opt_wait(headers.get("Retry-After") or headers.get("retry-after"))
        err.retry_after = stated

    if isinstance(err, LenzQuotaExceededError):
        upgrade_url = parsed.get("upgrade_url")
        err.upgrade_url = upgrade_url if isinstance(upgrade_url, str) else ""
        err.remaining = _opt_int(parsed.get("remaining"))
        if "remaining" not in parsed and "requested" not in parsed:
            pool, price = _opt_int(parsed.get("credits_remaining")), _opt_int(parsed.get("cost"))
            if pool is not None and price:
                err.remaining = pool // price
        err.requested = _opt_int(parsed.get("requested"))
        err.credit_balance = _opt_int(parsed.get("credits_remaining"))
        err.cost = _opt_int(parsed.get("cost"))
        resets_at = parsed.get("resets_at")
        err.resets_at = resets_at if isinstance(resets_at, str) and resets_at else None
    elif isinstance(err, LenzValidationError):
        if isinstance(parsed.get("errors"), list):
            err.errors = parsed["errors"]
        elif isinstance(parsed.get("detail"), list):
            err.errors = parsed["detail"]
        else:
            err.errors = []
    elif isinstance(err, LenzRateLimitError):
        err.limit = _opt_int(parsed.get("limit"))
        err.reset_in_seconds = _opt_int(parsed.get("reset_in_seconds"))
        if err.reset_in_seconds is None and "retry_after" in parsed and code != "review_in_flight":
            err.reset_in_seconds = _opt_int(parsed.get("retry_after"))
        rl_upgrade_url = parsed.get("upgrade_url")
        err.upgrade_url = rl_upgrade_url if isinstance(rl_upgrade_url, str) else ""
        for candidate in (
            headers.get("Retry-After"),
            headers.get("retry-after"),
            parsed.get("retry_after"),
            parsed.get("reset_in_seconds"),
            parsed.get("retry_after_seconds"),
        ):
            resolved = _opt_wait(candidate)
            if resolved is not None:
                err.retry_after = resolved
                break
        else:
            err.retry_after = 0

    stated_retry = _stated_retryable(parsed)
    if stated_retry is not None:
        err.retryable = stated_retry
    elif _is_internal_failure(status_code, parsed):
        err.retryable = False

    if status_code == 422 and code == "page_unreadable":
        err.retryable = False
        err.fix = _opt_str(parsed.get("hint")) or "Paste the page's text instead."
    elif 500 <= status_code < 600 and err.retryable is False:
        err.fix = (
            _opt_str(parsed.get("hint"))
            or "This failed on our side and sending the same request again will not help. "
            "If it keeps happening, contact support (https://lenz.io/contact) with the request id."
        )

    return err


def _stated_retryable(*bodies: dict[str, Any]) -> bool | None:
    candidates: list[Any] = [b["failure"].get("retryable") for b in bodies if isinstance(b.get("failure"), dict)]
    candidates += [b.get("retryable") for b in bodies]
    return next((c for c in candidates if isinstance(c, bool)), None)


def _is_internal_failure(status: int, body: dict[str, Any]) -> bool:
    return 500 <= status < 600 and body.get("code") == "internal"


def failure_will_not_succeed_again(status: int, body: Any) -> bool:
    """Whether a 5xx answer says sending the same request again cannot succeed."""
    if not isinstance(body, dict) or not 500 <= status < 600:
        return False
    stated = _stated_retryable(body)
    if stated is not None:
        return stated is False
    return _is_internal_failure(status, body)


_MAX_STATED_WAIT = 2_147_483


def _opt_wait(value: Any) -> int | None:
    seconds = _opt_int(value)
    return None if seconds is None else min(seconds, _MAX_STATED_WAIT)


def _opt_int(value: Any) -> int | None:
    if isinstance(value, str):
        value = value.strip()
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def _fix_hint_for(status_code: int) -> str:
    return {
        401: "Your credential is missing, invalid or expired. Check the key you passed, or get a new one at https://lenz.io/api-credentials.",
        403: "This key doesn't have access to that resource.",
        402: "Top up or upgrade at https://lenz.io/plans, or wait for the period reset.",
        404: (
            "Check the id or key the call names: nothing with it is visible to this credential. Retrying will not help."
        ),
        422: "Check the request body against the OpenAPI spec.",
        429: "Wait Retry-After seconds and retry.",
    }.get(status_code, "Retry; if the error persists, file an issue with the Request ID.")


__all__ = [
    "MAX_RETRY_AFTER_SLEEP",
    "NO_RETRY_429_CODES",
    "UPSTREAM_503_CODES",
    "USAGE_ERROR_CODES",
    "CheckFailed",
    "CheckFailedError",
    "CheckTimeout",
    "CheckTimeoutError",
    "LenzAPIError",
    "LenzApiVersionError",
    "LenzAuthError",
    "LenzConnectionError",
    "LenzError",
    "LenzGoneError",
    "LenzInvalidKeyError",
    "LenzInvalidResponseError",
    "LenzMissingKeyError",
    "LenzNotFoundError",
    "LenzPipelineError",
    "LenzQuotaExceededError",
    "LenzRateLimitError",
    "LenzRequestTimeoutError",
    "LenzTimeoutError",
    "LenzUpstreamUnavailableError",
    "LenzUsageError",
    "LenzValidationError",
    "LenzWebhookSignatureError",
    "ResponseHeaders",
    "ReviewFailed",
    "ReviewFailedError",
    "ReviewTimeout",
    "ReviewTimeoutError",
    "UsageErrorCode",
    "map_response_to_error",
    "unreadable_fields_error",
]
