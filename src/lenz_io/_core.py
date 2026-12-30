"""The shared core of the sync and async clients: every decision, no I/O.

Private. ``Lenz`` (``client.py``) and ``AsyncLenz`` (``async_client.py``) are
two thin drivers over this module: they send requests, sleep, and invoke
callbacks. Everything a call decides lives here once.
"""

from __future__ import annotations

import json
import logging
import math
import numbers
import operator
import os
import re
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal, TypedDict, TypeVar
from urllib.parse import quote, urlparse

import httpx
from pydantic import ValidationError

from . import __version__
from .errors import (
    INVALID_BODY_TEXT_MAX,
    MAX_RETRY_AFTER_SLEEP as MAX_RETRY_AFTER_SLEEP,
    NO_RETRY_429_CODES,
    UPSTREAM_503_CODES,
    CheckFailed,
    CheckTimeout,
    LenzAPIError,
    LenzApiVersionError,
    LenzConnectionError,
    LenzError,
    LenzInvalidKeyError,
    LenzInvalidResponseError,
    LenzMissingKeyError,
    LenzRequestTimeoutError,
    LenzUsageError,
    ResponseHeaders,
    ReviewFailed,
    ReviewTimeout,
    failure_will_not_succeed_again,
    map_response_to_error,
    unreadable_fields_error,
)
from .models import (
    Check,
    CheckItemInput,
    ExtractedStatement,
    FailureBlock,
    Finding,
    ReviewContinuation,
    ReviewContinueAccepted,
    ReviewFull,
    ReviewList,
    ReviewStarted,
    SuppliedSource,
    UncheckedItem,
    _Body,
    _Meta,
    _set_raw,
)

logger = logging.getLogger("lenz_io")

_E = TypeVar("_E", bound=LenzError)

#: The canonical API version requested via ``X-Lenz-API-Version`` on every call.
API_VERSION = "2027-02-01"
_VERSION_HEADER = "X-Lenz-API-Version"

DEFAULT_BASE_URL = "https://lenz.io/api/v1"
DEFAULT_TIMEOUT = 30.0
CHECK_TIMEOUT = 100.0
EXTRACT_TIMEOUT = 150.0
URL_TIMEOUT_FLOOR = 90.0
DEFAULT_MAX_RETRIES = 3
RETRY_BACKOFF = (1.0, 2.0, 4.0)
REVIEW_POLL_FLOOR = 5.0
REVIEW_POLL_DEFAULT = 10.0


class NotGiven:
    """Sentinel type for :data:`NOT_GIVEN` ("option was not passed")."""

    _instance: NotGiven | None = None

    def __new__(cls) -> NotGiven:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __bool__(self) -> Literal[False]:
        return False

    def __repr__(self) -> str:
        return "NOT_GIVEN"

    def __copy__(self) -> NotGiven:
        return self

    def __deepcopy__(self, memo: Any) -> NotGiven:
        return self


NOT_GIVEN: Final[NotGiven] = NotGiven()

_RESERVED_HEADERS = frozenset(
    {
        "x-lenz-api-version",
        "idempotency-key",
        "authorization",
        "content-type",
        "content-length",
        "host",
        "transfer-encoding",
    }
)

MAX_TIMEOUT_SECONDS = 2_147_483


def _seconds(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, numbers.Real)
        and math.isfinite(value)
        and 0 < float(value) <= MAX_TIMEOUT_SECONDS
    )


def _snapshot(value: Any) -> Any:
    return httpx.Timeout(value) if isinstance(value, httpx.Timeout) else value


def _check_timeout(value: Any, where: str) -> float | httpx.Timeout | None:
    if value is None or _seconds(value):
        return value  # type: ignore[no-any-return]
    if isinstance(value, httpx.Timeout):
        parts = (value.connect, value.read, value.write, value.pool)
        if not any(isinstance(p, (int, float)) and p > MAX_TIMEOUT_SECONDS for p in parts):
            return httpx.Timeout(value)
    elif isinstance(value, tuple) and len(value) == 4 and all(part is None or _seconds(part) for part in value):
        return httpx.Timeout(value)
    raise LenzUsageError(
        f"{where}: timeout must be a number of seconds greater than 0 and at most 2,147,483, None, an "
        f"httpx.Timeout or a (connect, read, write, pool) tuple of such numbers or None (got {value!r}).",
        code="invalid_option",
        param="timeout",
    )


def _check_retries(value: Any, where: str) -> int:
    count: int | None = None
    if not isinstance(value, bool):
        try:
            count = operator.index(value)
        except TypeError:
            count = None
    if count is None or count < 0:
        raise LenzUsageError(
            f"{where}: max_retries must be a whole number, 0 or more (got {value!r}).",
            code="invalid_option",
            param="max_retries",
        )
    return count


_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_HEADER_VALUE = re.compile(r"(?:[\x21-\x7e](?:[\t\x20-\x7e]*[\x21-\x7e])?)?")


def _check_headers(value: Any, where: str) -> tuple[tuple[str, str | None], ...]:
    if value is None:
        return ()
    if not isinstance(value, Mapping):
        raise LenzUsageError(
            f"{where}: extra_headers must be a mapping of header names to strings (got {value!r}).",
            code="invalid_header",
            param="extra_headers",
        )
    pairs: list[tuple[str, str | None]] = []
    for name, header in value.items():
        if not isinstance(name, str) or not _HEADER_NAME.fullmatch(name):
            raise LenzUsageError(
                f"{where}: a header name must be a non-empty token of ASCII letters, digits and "
                f"!#$%&'*+-.^_`|~ (got {name!r}).",
                code="invalid_header",
                param="extra_headers",
            )
        if name.lower() in _RESERVED_HEADERS:
            raise LenzUsageError(
                f"{where}: the {name} header is set by the SDK and cannot be passed in extra_headers.",
                code="invalid_header",
                param="extra_headers",
            )
        if header is not None and (not isinstance(header, str) or not _HEADER_VALUE.fullmatch(header)):
            raise LenzUsageError(
                f"{where}: the value of header {name} must be a string of visible ASCII characters, with "
                f"spaces and tabs only between them (not at either end), or None.",
                code="invalid_header",
                param="extra_headers",
            )
        pairs.append((name, header))
    return tuple(pairs)


def _merge_headers(
    lower: Sequence[tuple[str, str]], upper: Sequence[tuple[str, str | None]]
) -> tuple[tuple[str, str], ...]:
    merged: dict[str, tuple[str, str]] = {name.lower(): (name, value) for name, value in lower}
    for name, value in upper:
        if value is None:
            merged.pop(name.lower(), None)
        else:
            merged[name.lower()] = (name, value)
    return tuple(merged.values())


@dataclass(frozen=True)
class _CallOptions:
    timeout: float | httpx.Timeout | None = None
    max_retries: int | None = None
    headers: tuple[tuple[str, str | None], ...] = ()


_NO_OPTIONS: Final[_CallOptions] = _CallOptions()


def _call_options(
    timeout: float | httpx.Timeout | None,
    max_retries: int | None,
    extra_headers: Mapping[str, str | None] | None,
    where: str,
) -> _CallOptions:
    return _CallOptions(
        timeout=_check_timeout(timeout, where),
        max_retries=None if max_retries is None else _check_retries(max_retries, where),
        headers=_check_headers(extra_headers, where),
    )


def _given(options: _CallOptions) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if options.timeout is not None:
        out["timeout"] = options.timeout
    if options.max_retries is not None:
        out["max_retries"] = options.max_retries
    if options.headers:
        out["extra_headers"] = dict(options.headers)
    return out


@dataclass(frozen=True)
class _ClientOptions:
    timeout: float | httpx.Timeout | NotGiven | None = NOT_GIVEN
    max_retries: int | NotGiven = NOT_GIVEN
    headers: tuple[tuple[str, str], ...] = ()


def _resolve(
    call: _CallOptions,
    layer: _ClientOptions,
    client_timeout: httpx.Timeout,
    client_retries: int,
    floor: float | None,
    send_client_timeout: bool = False,
) -> tuple[httpx.Timeout | None, int, tuple[tuple[str, str], ...]]:
    timeout: httpx.Timeout | None
    if call.timeout is not None:
        timeout = httpx.Timeout(call.timeout)
    elif not isinstance(layer.timeout, NotGiven):
        timeout = httpx.Timeout(layer.timeout)
    elif floor is not None and client_timeout.read is not None and client_timeout.read < floor:
        timeout = httpx.Timeout(floor)
    else:
        timeout = httpx.Timeout(client_timeout) if send_client_timeout else None
    if call.max_retries is not None:
        retries = call.max_retries
    elif not isinstance(layer.max_retries, NotGiven):
        retries = layer.max_retries
    else:
        retries = client_retries
    return timeout, retries, _merge_headers(layer.headers, call.headers)


def _user_agent() -> str:
    return f"lenz-io-python/{__version__} (httpx {httpx.__version__})"


def _async_user_agent() -> str:
    return f"lenz-io-python/{__version__} (httpx {httpx.__version__}; async)"


def _supplied_sources_body(
    supplied_sources: Any,
    *,
    param: str = "supplied_sources",
) -> list[dict[str, Any]]:
    if isinstance(supplied_sources, (str, bytes)) or not isinstance(supplied_sources, Sequence):
        raise LenzUsageError(
            f"{param} must be a list of source dicts.",
            code="invalid_argument",
            param=param,
        )
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(supplied_sources):
        if isinstance(item, Mapping):
            out.append(dict(item))
        else:
            raise LenzUsageError(
                f"{param}[{idx}] must be a dict (got {type(item).__name__}).",
                code="invalid_argument",
                param=f"{param}[{idx}]",
            )
    return out


EXCLUDE_SOURCES_MAX = 20


def _exclude_sources_body(
    exclude_sources: Any,
    *,
    param: str = "exclude_sources",
) -> list[str]:
    if isinstance(exclude_sources, (str, bytes, bytearray)) or not isinstance(exclude_sources, Sequence):
        raise LenzUsageError(
            f"{param} must be a list of URLs, DOIs, or domains.",
            code="invalid_argument",
            param=param,
        )
    out: list[str] = []
    for idx, item in enumerate(exclude_sources):
        if not isinstance(item, str):
            raise LenzUsageError(
                f"{param}[{idx}] must be a string (got {type(item).__name__}).",
                code="invalid_argument",
                param=f"{param}[{idx}]",
            )
        out.append(item)
    if len(out) > EXCLUDE_SOURCES_MAX:
        raise LenzUsageError(
            f"{param} accepts at most {EXCLUDE_SOURCES_MAX} entries (got {len(out)}).",
            code="invalid_argument",
            param=param,
        )
    return out


def _page_step(current: ReviewList, page: int) -> tuple[list[Any], int | None]:
    sent = current.model_fields_set
    if "page" in sent and current.page != page:
        return [], None
    items = list(current.items)
    size = current.page_size if "page_size" in sent else 0
    if not current.items or size <= 0 or len(current.items) < size:
        return items, None
    if "total" in sent and page * size >= current.total:
        return items, None
    return items, page + 1


def _walk(fetch: Callable[[int], ReviewList], page: int) -> Iterator[Any]:
    next_page: int | None = page
    while next_page is not None:
        page = next_page
        items, next_page = _page_step(fetch(page), page)
        yield from items


PAGE_SIZE_MIN, PAGE_SIZE_MAX = 1, 100


def _check_page_size(page_size: int | None) -> int | None:
    if page_size is None:
        return None
    if isinstance(page_size, bool) or not isinstance(page_size, int) or not PAGE_SIZE_MIN <= page_size <= PAGE_SIZE_MAX:
        raise LenzUsageError(
            f"page_size must be a whole number from {PAGE_SIZE_MIN} to {PAGE_SIZE_MAX} (got page_size={page_size!r}).",
            code="invalid_page_size",
            param="page_size",
        )
    return page_size


class _PageSizeKw(TypedDict, total=False):
    page_size: int


def _page_size_kw(page_size: int | None) -> _PageSizeKw:
    return {} if page_size is None else {"page_size": page_size}


def _check_page(page: int) -> int:
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise LenzUsageError(
            f"page must be a whole number >= 1 (got page={page!r}).",
            code="invalid_page",
            param="page",
        )
    return page


def _optional_query_str(value: str | None, param: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise LenzUsageError(
            f"{param} must be a non-empty string (got {value!r}).",
            code="invalid_argument",
            param=param,
        )
    return value.strip()


def _optional_iso_datetime(value: str | datetime | None, param: str) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    return _optional_query_str(value, param)


def _list_reviews_params(
    *,
    page: int,
    page_size: int | None,
    status: str | None = None,
    created_after: str | datetime | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"page": _check_page(page)}
    checked_size = _check_page_size(page_size)
    if checked_size is not None:
        params["page_size"] = checked_size
    val = _optional_query_str(status, "status")
    if val is not None:
        params["status"] = val
    after = _optional_iso_datetime(created_after, "created_after")
    if after is not None:
        params["created_after"] = after
    return params


def _list_checks_params(
    *,
    page: int,
    page_size: int | None,
    verifier: str | None = None,
    review_id: str | None = None,
    status: str | None = None,
    created_after: str | datetime | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"page": _check_page(page)}
    checked_size = _check_page_size(page_size)
    if checked_size is not None:
        params["page_size"] = checked_size
    for name, raw in (
        ("verifier", verifier),
        ("review_id", review_id),
        ("status", status),
    ):
        val = _optional_query_str(raw, name)
        if val is not None:
            params[name] = val
    after = _optional_iso_datetime(created_after, "created_after")
    if after is not None:
        params["created_after"] = after
    return params


def _list_certificates_params(
    *,
    page: int,
    page_size: int | None,
    status: str | None = None,
    review_id: str | None = None,
    check_id: str | None = None,
    created_after: str | datetime | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"page": _check_page(page)}
    checked_size = _check_page_size(page_size)
    if checked_size is not None:
        params["page_size"] = checked_size
    for name, raw in (
        ("status", status),
        ("review_id", review_id),
        ("check_id", check_id),
    ):
        val = _optional_query_str(raw, name)
        if val is not None:
            params[name] = val
    after = _optional_iso_datetime(created_after, "created_after")
    if after is not None:
        params["created_after"] = after
    return params


def _first_page(page: int) -> int:
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise LenzUsageError(f"iter starts at page 1 or later (got page={page!r}).", code="invalid_page", param="page")
    return page


def _segment(value: Any, message: str, param: str | None = None) -> str:
    if not isinstance(value, str) or value in ("", ".", ".."):
        raise LenzUsageError(message, code="invalid_id", param=param)
    try:
        return quote(value, safe="")
    except UnicodeEncodeError:
        raise LenzUsageError(message, code="invalid_id", param=param) from None


def _call_key(idempotency_key: str | None, idempotency: bool) -> str | None:
    if idempotency_key is not None:
        return idempotency_key
    return uuid.uuid4().hex if idempotency else None


@contextmanager
def _carrying_key(key: str | None, *, unreadable: bool = False) -> Iterator[None]:
    try:
        yield
    except LenzError as exc:
        if key and exc.idempotency_key is None:
            exc.idempotency_key = key
        raise
    except ValueError as exc:
        if unreadable and key and getattr(exc, "idempotency_key", None) is None:
            exc.idempotency_key = key  # type: ignore[attr-defined]
        raise


def _names_the_job(field: str) -> Callable[[Any], bool]:
    def check(body: Any) -> bool:
        value = body.get(field) if isinstance(body, dict) else None
        return isinstance(value, str) and bool(value)

    return check


def _conflict_continuation_run_id(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    cont = body.get("continuation")
    if isinstance(cont, dict):
        nested = cont.get("run_id")
        if isinstance(nested, str) and nested:
            return nested
    flat = body.get("run_id")
    return flat if isinstance(flat, str) and flat else None


def _names_the_continuation(review_id: str) -> Callable[[Any], bool]:
    def check(body: Any) -> bool:
        if not isinstance(body, dict):
            return False
        return body.get("review_id") == review_id and _conflict_continuation_run_id(body) is not None

    return check


def _unexpected_answer(method: str, path: str, body: Any = None) -> LenzInvalidResponseError:
    status = body.http_status if isinstance(body, _Body) else 0
    headers = body.headers if isinstance(body, _Body) else ResponseHeaders()
    parsed = dict(body) if isinstance(body, dict) else None
    text = json.dumps(parsed, ensure_ascii=False) if parsed is not None else ""
    err = LenzInvalidResponseError(
        message=f"{method} {path} returned an unexpected response body.",
        cause="The answer is not the shape the API documents for this call (another job's body, or a proxy's).",
        fix="Retry; if it persists, contact support (https://lenz.io/contact) with the request id.",
        doc_url="https://lenz.io/docs/errors",
        request_id=headers.get("X-Request-ID") or "",
        status_code=status,
        body=parsed,
        body_text=text if len(text) <= INVALID_BODY_TEXT_MAX else text[:INVALID_BODY_TEXT_MAX] + "\u2026",
        headers=headers,
        served_version=(headers.get(_VERSION_HEADER) or "").strip() or None,
    )
    err.msg = "Expecting this call's answer"
    err.doc = text
    err.pos = 0
    err.lineno = 1
    err.colno = 1
    return err


def _wait_budget(value: Any, default: float, where: str) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, numbers.Real) or not math.isfinite(value):
        raise LenzUsageError(
            f"{where}: timeout must be a finite number of seconds, or None (got {value!r}).",
            code="invalid_option",
            param="timeout",
        )
    return value  # type: ignore[return-value]


def _is_full_review_body(body: Any, review_id: str) -> bool:
    return (
        isinstance(body, dict)
        and body.get("review_id") == review_id
        and isinstance(body.get("status"), str)
        and isinstance(body.get("findings"), list)
    )


def _is_continue_accepted_body(body: Any, review_id: str) -> bool:
    if not isinstance(body, dict) or body.get("review_id") != review_id:
        return False
    cont = body.get("continuation")
    return isinstance(cont, dict) and isinstance(cont.get("run_id"), str) and bool(cont["run_id"])


def _is_review_continuation_body(body: Any, review_id: str, run_id: str) -> bool:
    if not _is_full_review_body(body, review_id):
        return False
    cont = body.get("continuation")
    if not isinstance(cont, dict) or not isinstance(cont.get("status"), str):
        return False
    return cont.get("run_id") == run_id


def _unreadable_continuation_end(exc: Exception, review_id: str, run_id: str) -> bool:
    if not isinstance(exc, LenzInvalidResponseError):
        return False
    body = exc.body if isinstance(exc.body, dict) else {}
    if body.get("review_id") != review_id:
        return False
    cont = body.get("continuation")
    if not isinstance(cont, dict) or cont.get("run_id") != run_id:
        return False
    return cont.get("status") in ("completed", "failed", "cancelled")


def _continuation_status(review: ReviewFull) -> str:
    return review.continuation.status if review.continuation is not None else ""


def _is_check_body(body: Any, check_id: str) -> bool:
    return (
        isinstance(body, dict)
        and body.get("check_id") == check_id
        and isinstance(body.get("status"), str)
        and (body.get("status") == "queued" or body.get("findings") is None or isinstance(body.get("findings"), list))
    )


_CANCELLED_FAILURE = {
    "code": "cancelled",
    "detail": "Cancelled.",
    "failure_class": "cancelled",
    "retryable": False,
    "docs_url": "https://lenz.io/docs/errors#cancelled",
}


def _failure_of(job: Check | ReviewFull) -> FailureBlock | None:
    if job.failure is None and job.status == "cancelled":
        return FailureBlock.model_validate(_CANCELLED_FAILURE)
    return job.failure


def _check_failed(check: Check) -> CheckFailed:
    failure = _failure_of(check)
    code = (failure.code if failure else None) or ""
    hint = (failure.hint if failure else None) or ""
    detail = (failure.detail if failure else None) or ""
    retryable = failure.retryable if failure is not None and isinstance(failure.retryable, bool) else None
    return CheckFailed(
        message=f"Check failed: {code or 'the server sent no failure block'}",
        cause=hint or detail or code or "No failure block on the failed check.",
        fix=hint or ("Retry the same request after a short wait." if retryable else "Check the request and resubmit."),
        doc_url=(failure.docs_url if failure else "") or "https://lenz.io/docs/errors",
        check_id=check.check_id,
        error_code=code,
        failure_class=(failure.failure_class if failure else "") or "",
        retryable=retryable,
        hint=hint,
        check=check,
    )


def _review_failed(review: ReviewFull) -> ReviewFailed:
    failure = _failure_of(review)
    code = (failure.code if failure else None) or ""
    hint = (failure.hint if failure else None) or ""
    detail = (failure.detail if failure else None) or ""
    retryable = failure.retryable if failure is not None and isinstance(failure.retryable, bool) else None
    return ReviewFailed(
        message=f"Review failed: {code or 'the server sent no failure block'}",
        cause=hint or detail or code or "No failure block on the failed review.",
        fix=hint or ("Retry the same draft after a short wait." if retryable else "Check the draft and resubmit."),
        doc_url=(failure.docs_url if failure else "") or "https://lenz.io/docs/errors",
        review_id=review.review_id,
        error_code=code,
        failure_class=(failure.failure_class if failure else "") or "",
        retryable=retryable,
        hint=hint,
        review=review,
    )


def _continuation_failed(review: ReviewFull) -> ReviewFailed:
    cont = review.continuation
    failure = cont.failure if cont is not None else None
    if failure is None and cont is not None and cont.status == "cancelled":
        failure = FailureBlock.model_validate(_CANCELLED_FAILURE)
    code = (failure.code if failure else None) or ""
    hint = (failure.hint if failure else None) or ""
    detail = (failure.detail if failure else None) or ""
    retryable = failure.retryable if failure is not None and isinstance(failure.retryable, bool) else None
    return ReviewFailed(
        message=f"Review continuation failed: {code or 'the server sent no failure block'}",
        cause=hint or detail or code or "No failure block on the failed review continuation.",
        fix=hint or ("Retry the continuation after a short wait." if retryable else "Inspect the review and retry."),
        doc_url=(failure.docs_url if failure else "") or "https://lenz.io/docs/errors",
        review_id=review.review_id,
        run_id=(cont.run_id or None) if cont is not None else None,
        error_code=code,
        failure_class=(failure.failure_class if failure else "") or "",
        retryable=retryable,
        hint=hint,
        review=review,
    )


def _check_served_version(response: httpx.Response) -> None:
    if response.status_code >= 400:
        return
    served = (response.headers.get(_VERSION_HEADER) or "").strip()
    if not served or served == API_VERSION:
        return
    try:
        parsed = response.json() if response.content else None
    except ValueError:
        parsed = None
    raise LenzApiVersionError(
        message=f"The API answered {served}; this SDK reads {API_VERSION} only.",
        cause=f"The response carries {_VERSION_HEADER}: {served}.",
        fix="Upgrade lenz-io or check the server API version configuration.",
        doc_url="https://lenz.io/docs/errors",
        request_id=response.headers.get("X-Request-ID") or "",
        status_code=response.status_code,
        body=parsed if isinstance(parsed, dict) else None,
        served_version=served,
        expected_version=API_VERSION,
        headers=ResponseHeaders(dict(response.headers)),
    )


def _stated_retry_after(response: httpx.Response) -> int | None:
    raw = response.headers.get("Retry-After")
    if response.status_code == 503 and _body_error_code(response) in UPSTREAM_503_CODES:
        body = _json_or_none(response)
        stated = body.get("retry_after") if isinstance(body, dict) else None
        if stated is None or str(stated).strip() == "":
            stated = body.get("retry_after_seconds") if isinstance(body, dict) else None
        if stated is not None and str(stated).strip() != "":
            raw = stated
    if raw is None or str(raw).strip() == "":
        try:
            body = response.json()
        except Exception:
            return None
        if not isinstance(body, dict):
            return None
        raw = body.get("retry_after")
        if raw is None or str(raw).strip() == "":
            raw = body.get("reset_in_seconds")
        if raw is None or str(raw).strip() == "":
            raw = body.get("retry_after_seconds")
    if raw is None or str(raw).strip() == "":
        return None
    try:
        seconds = float(raw)
        if not math.isfinite(seconds):
            return None
        return int(min(max(seconds, 0.0), MAX_TIMEOUT_SECONDS))
    except (TypeError, ValueError):
        return None


def _json_or_none(response: httpx.Response) -> Any:
    try:
        return response.json()
    except Exception:
        return None


def _body_error_code(response: httpx.Response) -> str:
    try:
        body = response.json()
    except Exception:
        return ""
    if not isinstance(body, dict):
        return ""
    code = body.get("code")
    return code if isinstance(code, str) else ""


def _aborts_on_long_stated_wait(response: httpx.Response) -> bool:
    if response.status_code == 429:
        return True
    return response.status_code == 503 and _body_error_code(response) in UPSTREAM_503_CODES


def _retry_sleep(attempt: int) -> float:
    if attempt < len(RETRY_BACKOFF):
        return RETRY_BACKOFF[attempt]
    return RETRY_BACKOFF[-1]


NotGiven.__module__ = "lenz_io.client"


# ── client settings ──────────────────────────────────────────────────────

_ASCII_SPACE = " \t\n\r\f\v"
_API_KEY = re.compile(r"[\x21-\x7e]+")


def _client_settings(
    api_key: str | None,
    base_url: str | None,
    timeout: Any,
    max_retries: Any,
    where: str,
) -> tuple[str, str, float | httpx.Timeout | None, int]:
    checked_timeout = _check_timeout(DEFAULT_TIMEOUT if isinstance(timeout, NotGiven) else timeout, where)
    retries = _check_retries(max_retries, where)
    from_env = api_key is None
    key = ((os.environ.get("LENZ_API_KEY") or "") if api_key is None else api_key).strip(_ASCII_SPACE)
    _check_api_key(key, where, from_env=from_env)
    url = (base_url or os.environ.get("LENZ_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
    return key, url, checked_timeout, retries


def _borrowed_user_agent(client_headers: Mapping[str, str], user_agent: str | None, sdk_agent: str) -> str:
    if user_agent:
        return user_agent
    own = client_headers.get("User-Agent", "")
    if own and not own.startswith("python-httpx/"):
        return own
    return sdk_agent


def _check_user_agent(value: Any, where: str) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not _HEADER_VALUE.fullmatch(value):
        raise LenzUsageError(
            f"{where}: user_agent must be a string of visible ASCII characters, with spaces and tabs only "
            f"between them (got {value!r}).",
            code="invalid_header",
            param="user_agent",
        )
    return value


def _check_api_key(key: str, where: str, *, from_env: bool = False) -> None:
    if not key or _API_KEY.fullmatch(key):
        return
    source = "The LENZ_API_KEY environment variable" if from_env else "The api_key"
    raise LenzInvalidKeyError(
        message=f"{where}: the API key is not valid.",
        cause=(
            f"{source} contains a character a key never has (a space, a line break, another control "
            "character or a non-ASCII character)."
        ),
        fix=(
            "Pass the key exactly as https://lenz.io/api-credentials shows it: printable ASCII, no "
            "spaces or line breaks inside it."
        ),
        doc_url="https://lenz.io/docs/auth",
    )


def _copy_api_key(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise LenzUsageError(
            f"with_options(): api_key must be a string or None (got {type(value).__name__}).",
            code="invalid_option",
            param="api_key",
        )
    key = value.strip(_ASCII_SPACE)
    _check_api_key(key, "with_options()")
    return key


_SURROGATE = re.compile("[\ud800-\udfff]")


def _well_formed(value: Any) -> Any:
    if isinstance(value, str):
        if _SURROGATE.search(value) is None:
            return value
        return value.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    if isinstance(value, dict):
        return {_well_formed(k): _well_formed(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_well_formed(v) for v in value]
    return value


def _default_headers(user_agent: str) -> dict[str, str]:
    return {
        "User-Agent": user_agent,
        "X-Lenz-API-Version": API_VERSION,
        "Accept": "application/json",
    }


def _with_options_layer(
    layer: _ClientOptions,
    timeout: float | httpx.Timeout | NotGiven | None,
    max_retries: int | NotGiven,
    extra_headers: Mapping[str, str | None] | None,
) -> _ClientOptions:
    if not isinstance(timeout, NotGiven):
        timeout = _check_timeout(timeout, "with_options()")
    if not isinstance(max_retries, NotGiven):
        max_retries = _check_retries(max_retries, "with_options()")
    headers = _check_headers(extra_headers, "with_options()")
    return _ClientOptions(
        timeout=_snapshot(layer.timeout) if isinstance(timeout, NotGiven) else timeout,
        max_retries=layer.max_retries if isinstance(max_retries, NotGiven) else max_retries,
        headers=_merge_headers(layer.headers, headers),
    )


# ── request bodies ───────────────────────────────────────────────────────

_API_REVIEW_BLANK = "text: send the draft, or one public http(s) URL."


def _key_header(idempotency_key: str | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return headers


def _blank(value: Any) -> bool:
    return isinstance(value, str) and not value.strip()


def _extract_payload(
    *,
    text: str,
    language: str,
    focus: str,
    locate: bool | None,
    context: str | None = None,
) -> dict[str, Any]:
    if not isinstance(text, str) or _blank(text):
        raise LenzUsageError("text is required.", code="blank_input", param="text")
    validated_context = _validate_review_context(context)
    if validated_context is not None and isinstance(text, str) and _is_bare_url(text):
        raise LenzUsageError(
            "context is not supported when text is a URL.",
            code="conflicting_input",
            param="context",
        )
    payload: dict[str, Any] = {"text": text}
    if validated_context is not None:
        payload["context"] = validated_context
    if language:
        payload["language"] = language
    if focus:
        payload["focus"] = focus
    if locate is not None:
        payload["locate"] = locate
    return payload


def _validate_max_checks(max_checks: int | None) -> int | None:
    if max_checks is None:
        return None
    if isinstance(max_checks, bool) or not isinstance(max_checks, int) or max_checks < 1:
        raise LenzUsageError(
            f"max_checks must be an integer >= 1 (got {max_checks!r}).",
            code="invalid_argument",
            param="max_checks",
        )
    return max_checks


REVIEW_CONTEXT_MAX = 1_500


def _is_bare_url(text: str) -> bool:
    stripped = text.strip()
    if not stripped or any(ch.isspace() for ch in stripped):
        return False
    if not stripped.lower().startswith(("http://", "https://")):
        return False
    try:
        return bool(urlparse(stripped).hostname)
    except ValueError:
        return False


def _validate_review_context(context: str | None) -> str | None:
    if context is None:
        return None
    if not isinstance(context, str):
        raise LenzUsageError(
            f"context must be a string (got {type(context).__name__}).",
            code="invalid_argument",
            param="context",
        )
    trimmed = context.strip()
    if not trimmed or len(trimmed) > REVIEW_CONTEXT_MAX:
        raise LenzUsageError(
            f"context must be 1 to {REVIEW_CONTEXT_MAX} characters after trimming.",
            code="invalid_argument",
            param="context",
        )
    return trimmed


_VALID_VERIFIERS: tuple[str, ...] = ("fact", "citation", "math", "visual", "logic", "reference")
_CHECK_VERIFIERS: tuple[str, ...] = ("fact", "citation")
CHECK_ITEMS_MAX = 20
_ALLOWED_CHECK_ITEM_KEYS: frozenset[str] = frozenset(CheckItemInput.__annotations__.keys())


def _validate_verifiers(verifiers: Sequence[str] | None) -> list[str] | None:
    if verifiers is None:
        return None
    if isinstance(verifiers, (str, bytes)) or not isinstance(verifiers, Sequence):
        raise LenzUsageError(
            "verifiers must be a non-empty sequence of 'fact', 'citation', 'math', 'visual', 'logic', or 'reference'.",
            code="invalid_argument",
            param="verifiers",
        )
    if not verifiers:
        raise LenzUsageError(
            "verifiers must include at least one verifier.",
            code="empty_list",
            param="verifiers",
        )
    out: list[str] = []
    seen: set[str] = set()
    for item in verifiers:
        if not isinstance(item, str) or item not in _VALID_VERIFIERS:
            raise LenzUsageError(
                f"verifiers values must be one of {_VALID_VERIFIERS} (got {item!r}).",
                code="invalid_argument",
                param="verifiers",
            )
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _review_payload(
    *,
    text: str,
    max_checks: int | None = None,
    verifiers: Sequence[str] | None = None,
    suggest_edits: bool = False,
    language: str = "",
    webhook_url: str | None = None,
    visibility: str = "private",
    supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
    exclude_sources: Sequence[str] | None = None,
    context: str | None = None,
) -> dict[str, Any]:
    if not text or not text.strip():
        raise LenzUsageError(_API_REVIEW_BLANK, code="blank_input", param="text")
    validated_max_checks = _validate_max_checks(max_checks)
    validated_verifiers = _validate_verifiers(verifiers)
    validated_context = _validate_review_context(context)
    if validated_context is not None and _is_bare_url(text):
        raise LenzUsageError(
            "context is not supported when text is a URL.",
            code="conflicting_input",
            param="context",
        )
    payload: dict[str, Any] = {"text": text}
    if validated_context is not None:
        payload["context"] = validated_context
    if validated_max_checks is not None:
        payload["max_checks"] = validated_max_checks
    if validated_verifiers is not None:
        payload["verifiers"] = validated_verifiers
    if suggest_edits:
        payload["suggest_edits"] = True
    if language:
        payload["language"] = language
    if webhook_url is not None:
        payload["webhook_url"] = webhook_url
    if visibility:
        payload["visibility"] = visibility
    if supplied_sources is not None:
        payload["supplied_sources"] = _supplied_sources_body(supplied_sources)
    if exclude_sources is not None:
        payload["exclude_sources"] = _exclude_sources_body(exclude_sources)
    return payload


def _continue_review_payload(
    *,
    item_ids: Sequence[str] | None = None,
    verifiers: Sequence[str] | None = None,
    max_checks: int | None = None,
) -> dict[str, Any]:
    if item_ids is not None and verifiers is not None:
        raise LenzUsageError(
            "Cannot combine item_ids with verifiers.",
            code="conflicting_input",
            param="item_ids",
        )
    payload: dict[str, Any] = {}
    if item_ids is not None:
        if isinstance(item_ids, (str, bytes, bytearray)) or not isinstance(item_ids, Sequence):
            raise LenzUsageError(
                "item_ids must be a non-empty sequence of item_id strings.",
                code="invalid_argument",
                param="item_ids",
            )
        if not item_ids:
            raise LenzUsageError(
                "item_ids must include at least one item_id.",
                code="empty_list",
                param="item_ids",
            )
        if len(item_ids) > 200:
            raise LenzUsageError(
                f"item_ids accepts at most 200 items (got {len(item_ids)}).",
                code="invalid_argument",
                param="item_ids",
            )
        cleaned_ids: list[str] = []
        for idx, item in enumerate(item_ids):
            if not isinstance(item, str):
                raise LenzUsageError(
                    f"item_ids[{idx}] must be a string (got {type(item).__name__}).",
                    code="invalid_argument",
                    param=f"item_ids[{idx}]",
                )
            if _blank(item):
                raise LenzUsageError(
                    f"item_ids[{idx}] is blank.",
                    code="blank_item",
                    param=f"item_ids[{idx}]",
                )
            cleaned_ids.append(item.strip())
        payload["item_ids"] = cleaned_ids
    validated_verifiers = _validate_verifiers(verifiers)
    if validated_verifiers is not None:
        payload["verifiers"] = validated_verifiers
    validated_max_checks = _validate_max_checks(max_checks)
    if validated_max_checks is not None:
        payload["max_checks"] = validated_max_checks
    return payload


def _check_item_body(
    item: Any,
    index: int,
    param: str,
    *,
    verifier: str = "fact",
) -> dict[str, Any]:
    if isinstance(item, str):
        if _blank(item):
            raise LenzUsageError(f"{param}[{index}] is blank.", code="blank_item", param=f"{param}[{index}]")
        return {"statement": item}
    if isinstance(item, ExtractedStatement):
        dumped: dict[str, Any] = {"statement": item.statement}
        if item.positions is not None:
            dumped["positions"] = [p.model_dump() for p in item.positions]
        if _blank(dumped["statement"]):
            raise LenzUsageError(f"{param}[{index}] is blank.", code="blank_item", param=f"{param}[{index}]")
        return dumped
    if isinstance(item, UncheckedItem):
        iv = item.verifier.strip().lower()
        if iv not in _CHECK_VERIFIERS:
            raise LenzUsageError(
                f"{param}[{index}] is a {iv} item; /check supports fact and citation only.",
                code="invalid_argument",
                param=f"{param}[{index}]",
            )
        if _blank(item.statement):
            raise LenzUsageError(f"{param}[{index}] is blank.", code="blank_item", param=f"{param}[{index}]")
        dumped = {"statement": item.statement}
        if item.positions:
            dumped["positions"] = [p.model_dump() for p in item.positions]
        if verifier == "citation" and isinstance(item.citation, str) and item.citation.strip():
            dumped["cite"] = item.citation.strip()
        return dumped
    if isinstance(item, Finding):
        iv = item.verifier.strip().lower()
        if iv not in _CHECK_VERIFIERS:
            raise LenzUsageError(
                f"{param}[{index}] is a {iv} finding; /check supports fact and citation only.",
                code="invalid_argument",
                param=f"{param}[{index}]",
            )
        dumped = {}
        if item.statement is not None:
            dumped["statement"] = item.statement
        if item.positions:
            dumped["positions"] = [p.model_dump() for p in item.positions]
        if verifier == "citation" and item.citation is not None:
            cited = item.citation.cited
            if cited.doi and cited.doi.strip():
                dumped["doi"] = cited.doi
            elif cited.url and cited.url.strip():
                dumped["url"] = cited.url
            elif cited.reference and cited.reference.strip():
                dumped["cite"] = cited.reference.strip()
            if cited.quotes:
                dumped["quotes"] = list(cited.quotes)
        stmt = dumped.get("statement")
        if not isinstance(stmt, str) or _blank(stmt):
            raise LenzUsageError(f"{param}[{index}] is blank.", code="blank_item", param=f"{param}[{index}]")
        return dumped
    if isinstance(item, Mapping):
        body = dict(item)
        for key in body:
            if not isinstance(key, str) or key not in _ALLOWED_CHECK_ITEM_KEYS:
                raise LenzUsageError(
                    f"{param}[{index}].{key} is not a supported check item field in API version {API_VERSION}.",
                    code="invalid_argument",
                    param=f"{param}[{index}].{key}",
                )
        stmt = body.get("statement")
        if not isinstance(stmt, str) or _blank(stmt):
            raise LenzUsageError(f"{param}[{index}] is blank.", code="blank_item", param=f"{param}[{index}]")
        return body
    raise LenzUsageError(
        f"{param}[{index}] must be a string or dict (got {type(item).__name__}).",
        code="invalid_argument",
        param=f"{param}[{index}]",
    )


def _check_payload(
    *,
    statement: Any = None,
    items: Sequence[Any] | None = None,
    statements: Sequence[Any] | None = None,
    verifier: str = "fact",
    suggest_edits: bool | None = None,
    context: str | None = None,
    supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
    exclude_sources: Sequence[str] | None = None,
    language: str = "",
    visibility: str = "",
    webhook_url: str | None = None,
    wait: bool | None = None,
) -> dict[str, Any]:
    if not isinstance(verifier, str) or verifier.strip().lower() not in _CHECK_VERIFIERS:
        raise LenzUsageError(
            f"verifier={verifier!r} is not supported on /check; use 'fact' or 'citation' "
            "(for 'math', 'visual', 'logic', or 'reference', use review(..., verifiers=[...])).",
            code="invalid_argument",
            param="verifier",
        )
    v_norm = verifier.strip().lower()

    if suggest_edits is not None and not isinstance(suggest_edits, bool):
        raise LenzUsageError(
            f"suggest_edits must be a bool (got {type(suggest_edits).__name__}).",
            code="invalid_argument",
            param="suggest_edits",
        )

    given_forms = sum(x is not None for x in (statement, items, statements))
    if given_forms > 1:
        raise LenzUsageError(
            "check() takes one of items, statements, or statement.",
            code="conflicting_input",
            param="items",
        )

    param_name = "items"
    raw_items: Sequence[Any]
    if items is not None:
        if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
            raise LenzUsageError("items must be a list of statements or dicts.", code="invalid_argument", param="items")
        raw_items = items
    elif statements is not None:
        param_name = "statements"
        if isinstance(statements, (str, bytes)) or not isinstance(statements, Sequence):
            raise LenzUsageError(
                "statements must be a list of statements or dicts.", code="invalid_argument", param="statements"
            )
        raw_items = statements
    elif statement is not None:
        param_name = "statement"
        if isinstance(statement, str):
            if _blank(statement):
                raise LenzUsageError("statement is required.", code="blank_input", param="statement")
            raw_items = [{"statement": statement}]
        elif isinstance(statement, Sequence) and not isinstance(statement, (bytes, bytearray)):
            raw_items = statement
        else:
            raise LenzUsageError(
                f"statement must be a string or sequence (got {type(statement).__name__}).",
                code="invalid_argument",
                param="statement",
            )
    else:
        raise LenzUsageError("items is required.", code="blank_input", param="items")

    if not raw_items:
        raise LenzUsageError(f"{param_name} is required.", code="empty_list", param=param_name)
    if len(raw_items) > CHECK_ITEMS_MAX:
        raise LenzUsageError(
            f"{param_name} accepts at most {CHECK_ITEMS_MAX} items (got {len(raw_items)}).",
            code="invalid_argument",
            param=param_name,
        )

    normalized_items = [_check_item_body(item, idx, param_name, verifier=v_norm) for idx, item in enumerate(raw_items)]

    payload: dict[str, Any] = {
        "verifier": v_norm,
        "items": normalized_items,
    }
    if suggest_edits is not None:
        payload["suggest_edits"] = suggest_edits
    if context is not None:
        payload["context"] = context
    if supplied_sources is not None:
        payload["supplied_sources"] = _supplied_sources_body(supplied_sources)
    if exclude_sources is not None:
        payload["exclude_sources"] = _exclude_sources_body(exclude_sources)
    if language:
        payload["language"] = language
    if visibility:
        payload["visibility"] = visibility
    if webhook_url is not None:
        payload["webhook_url"] = webhook_url
    if wait is not None:
        payload["wait"] = bool(wait)
    return payload


def _no_key(idempotency: bool) -> dict[str, Any]:
    return {} if idempotency else {"idempotency": False}


def _job_key(idempotency_key: str | None, idempotency: bool = True) -> str | None:
    if idempotency_key is not None:
        return idempotency_key or None
    return uuid.uuid4().hex if idempotency else None


_VALID_TRIAGE: tuple[str, ...] = ("fix", "review", "ok", "not_checked")


def _review_params(triage: Sequence[str] | None = None, run_id: str | None = None) -> dict[str, Any] | None:
    triage_list: list[str] = []
    if triage is not None:
        if isinstance(triage, (str, bytes)) or not isinstance(triage, Sequence):
            raise LenzUsageError(
                "triage must be a sequence of 'fix', 'review', 'ok', or 'not_checked'.",
                code="invalid_argument",
                param="triage",
            )
        for item in triage:
            if not isinstance(item, str) or item not in _VALID_TRIAGE:
                raise LenzUsageError(
                    f"triage values must be one of {_VALID_TRIAGE} (got {item!r}).",
                    code="invalid_argument",
                    param="triage",
                )
            triage_list.append(item)
    checked_run_id = _optional_query_str(run_id, "run_id")
    params: dict[str, Any] = {}
    if triage_list:
        params["triage"] = triage_list
    if checked_run_id is not None:
        params["run_id"] = checked_run_id
    return params or None


# ── per-operation recovery ───────────────────────────────────────────────


def _review_started_by_conflict(exc: LenzError) -> ReviewStarted | None:
    conflict = exc.body if isinstance(exc.body, dict) else {}
    review_id = conflict.get("review_id")
    if exc.status_code == 409 and exc.code == "idempotency_conflict" and isinstance(review_id, str) and review_id:
        started = ReviewStarted(review_id=review_id, status="queued")
        _settled_by(started, exc, conflict)
        return started
    return None


def _check_started_by_conflict(exc: LenzError) -> Check | None:
    conflict = exc.body if isinstance(exc.body, dict) else {}
    existing = conflict.get("check_id")
    if exc.status_code == 409 and exc.code == "idempotency_conflict" and isinstance(existing, str) and existing:
        check = Check(check_id=existing, status="queued")
        _settled_by(check, exc, conflict)
        return check
    return None


def _continue_started_by_conflict(exc: LenzError, review_id: str) -> ReviewContinueAccepted | None:
    conflict = exc.body if isinstance(exc.body, dict) else {}
    body_review_id = conflict.get("review_id")
    run_id = _conflict_continuation_run_id(conflict)
    if (
        exc.status_code == 409
        and exc.code == "idempotency_conflict"
        and body_review_id == review_id
        and run_id is not None
    ):
        cont_raw = conflict.get("continuation")
        cont = ReviewContinuation(run_id=run_id, status="queued")
        if isinstance(cont_raw, dict):
            try:
                parsed = ReviewContinuation.model_validate(cont_raw)
                if parsed.run_id:
                    cont = parsed
            except ValueError:
                pass
        poll_after = conflict.get("poll_after_seconds")
        started = ReviewContinueAccepted(
            review_id=review_id,
            continuation=cont,
            poll_after_seconds=poll_after if isinstance(poll_after, int) and not isinstance(poll_after, bool) else None,
        )
        _settled_by(started, exc, conflict)
        return started
    return None


def _settled_by(
    started: ReviewStarted | ReviewContinueAccepted | Check,
    exc: LenzError,
    conflict: dict[str, Any],
) -> None:
    _set_raw(started, conflict, _Meta(exc.status_code, ResponseHeaders(exc.headers)))
    started._settled_by_conflict = True


def _already_deleted(exc: LenzError) -> bool | None:
    if exc.status_code == 404 and exc.served_version in (None, API_VERSION):
        return True
    return None


# ── HTTP transport & retry ladder ────────────────────────────────────────


def _request_settings(
    options: _CallOptions,
    layer: _ClientOptions,
    client_timeout: httpx.Timeout,
    client_retries: int,
    floor: float | None,
    timeout: float | httpx.Timeout | None,
    max_retries: int | None,
    send_client_timeout: bool = False,
) -> tuple[httpx.Timeout | None, int, tuple[tuple[str, str], ...]]:
    resolved, retries, option_headers = _resolve(
        options, layer, client_timeout, client_retries, floor, send_client_timeout
    )
    if timeout is not None:
        resolved = httpx.Timeout(timeout)
    if max_retries is not None:
        retries = max_retries
    return resolved, retries, option_headers


def _prepare(
    *,
    api_key: str,
    base_url: str,
    path: str,
    headers: dict[str, str] | None,
    option_headers: Sequence[tuple[str, str]],
    auth_required: bool,
    auth_optional: bool,
    timeout: httpx.Timeout | None,
    user_agent: str | None = None,
    has_body: bool = True,
) -> tuple[str, dict[str, str], Any]:
    if auth_required and not api_key:
        raise LenzMissingKeyError(
            message="API key required",
            cause="This method requires authentication; no API key was provided.",
            fix="Pass api_key= to Lenz(), set LENZ_API_KEY env var, or get one at https://lenz.io/api-credentials.",
            doc_url="https://lenz.io/docs/auth",
        )

    url = f"{base_url}{path}"
    req_headers = {"User-Agent": user_agent} if user_agent else {}
    req_headers.update(headers or {})
    for name, value in option_headers:
        for same in [k for k in req_headers if k.lower() == name.lower()]:
            del req_headers[same]
        req_headers[name] = value
    if api_key and (auth_required or auth_optional):
        req_headers["Authorization"] = f"Bearer {api_key}"
    if has_body:
        req_headers.setdefault("Content-Type", "application/json")
    req_headers[_VERSION_HEADER] = API_VERSION
    req_timeout = httpx.USE_CLIENT_DEFAULT if timeout is None else timeout
    return url, req_headers, req_timeout


NOT_SENDABLE = (
    httpx.UnsupportedProtocol,
    httpx.LocalProtocolError,
    httpx.InvalidURL,
    httpx.DecodingError,
    httpx.TooManyRedirects,
    httpx.StreamError,
)


def _not_sendable(exc: Exception, method: str, path: str) -> LenzConnectionError:
    err = LenzConnectionError(
        message=f"{method} {path} could not be completed: {exc}",
        cause=str(exc) or type(exc).__name__,
        fix="Check base_url (an http or https URL) and any header or transport you configured.",
        doc_url="https://lenz.io/docs/errors",
    )
    err.retryable = False
    err.__cause__ = exc
    return err


def _after_transport_error(exc: httpx.TransportError, attempt: int, retries: int, method: str, path: str) -> float:
    if attempt >= retries:
        cls = LenzRequestTimeoutError if isinstance(exc, httpx.TimeoutException) else LenzConnectionError
        raise cls(
            message=f"{method} {path} failed after {attempt + 1} attempts: {exc}",
            cause=str(exc),
            fix="Check your network connection; verify base_url is reachable.",
            doc_url="https://lenz.io/docs/errors",
        ) from exc
    return _retry_sleep(attempt)


def _invalid_answer(response: httpx.Response, message: str, cause: str, msg: str) -> LenzInvalidResponseError:
    text = response.text
    err = LenzInvalidResponseError(
        message=message,
        cause=cause,
        fix="Check base_url and any proxy between you and the API; quote the request id to support.",
        doc_url="https://lenz.io/docs/errors",
        request_id=response.headers.get("X-Request-ID") or "",
        status_code=response.status_code,
        body=None,
        body_text=text if len(text) <= INVALID_BODY_TEXT_MAX else text[:INVALID_BODY_TEXT_MAX] + "\u2026",
        headers=ResponseHeaders(dict(response.headers)),
        served_version=(response.headers.get(_VERSION_HEADER) or "").strip() or None,
    )
    err.msg = msg
    err.doc = text
    err.pos = 0
    err.lineno = 1
    err.colno = 1
    return err


def _success_body(response: httpx.Response, method: str, path: str) -> Any:
    if 300 <= response.status_code < 400:
        raise _invalid_answer(
            response,
            f"{method} {path} answered HTTP {response.status_code}, a redirect"
            + (f" to {response.headers['Location']}." if response.headers.get("Location") else "."),
            "The Lenz API never redirects: something between you and it answered in its place.",
            "Expecting value",
        )
    if not response.content.strip():
        raise _invalid_answer(
            response,
            f"{method} {path} answered HTTP {response.status_code} with an empty body.",
            "Every Lenz API answer has a JSON body: something else answered in its place.",
            "Expecting value",
        )
    try:
        parsed = response.json()
    except ValueError as exc:
        text = response.text
        err = LenzInvalidResponseError(
            message=f"{method} {path} answered HTTP {response.status_code} with a body that is not JSON.",
            cause="Something other than the Lenz API answered (a proxy, a captive portal, a load balancer).",
            fix="Check base_url and any proxy between you and the API; quote the request id to support.",
            doc_url="https://lenz.io/docs/errors",
            request_id=response.headers.get("X-Request-ID") or "",
            status_code=response.status_code,
            body=None,
            body_text=text if len(text) <= INVALID_BODY_TEXT_MAX else text[:INVALID_BODY_TEXT_MAX] + "\u2026",
            headers=ResponseHeaders(dict(response.headers)),
            served_version=(response.headers.get(_VERSION_HEADER) or "").strip() or None,
        )
        decode = exc if isinstance(exc, json.JSONDecodeError) else None
        err.msg = decode.msg if decode else str(exc)
        err.doc = decode.doc if decode else text
        err.pos = decode.pos if decode else 0
        err.lineno = decode.lineno if decode else 1
        err.colno = decode.colno if decode else 1
        raise err from exc
    if not isinstance(parsed, dict):
        raise _invalid_answer(
            response,
            f"{method} {path} answered HTTP {response.status_code} with JSON that is not an object "
            f"({type(parsed).__name__}).",
            "The answer is not the JSON object the API documents for this call.",
            "Expecting a JSON object",
        )
    return _Body(
        parsed,
        http_status=response.status_code,
        headers=ResponseHeaders(dict(response.headers)),
        unreadable=lambda exc: _unreadable_fields(response, method, path, parsed, exc),
    )


def _unreadable_fields(
    response: httpx.Response, method: str, path: str, parsed: dict[str, Any], exc: ValidationError
) -> LenzInvalidResponseError:
    return unreadable_fields_error(
        exc,
        body=parsed,
        status_code=response.status_code,
        headers=ResponseHeaders(dict(response.headers)),
        what=f"{method} {path} answered HTTP {response.status_code}",
        text=response.text,
    )


_Done = tuple[Literal[True], Any]
_Again = tuple[Literal[False], float]


def _after_response(
    response: httpx.Response,
    attempt: int,
    retries: int,
    method: str,
    path: str,
    req_headers: Mapping[str, str],
    conflict_settles: Callable[[Any], bool] | None,
) -> _Done | _Again:
    if 300 <= response.status_code < 400:
        _success_body(response, method, path)
    _check_served_version(response)

    if response.status_code < 400:
        return True, _success_body(response, method, path)

    if (
        attempt < retries
        and response.status_code == 409
        and req_headers.get("Idempotency-Key")
        and _body_error_code(response) == "idempotency_conflict"
        and not (conflict_settles is not None and conflict_settles(_json_or_none(response)))
    ):
        stated = _stated_retry_after(response)
        return False, stated if stated is not None and stated <= MAX_RETRY_AFTER_SLEEP else _retry_sleep(attempt)

    if (
        attempt < retries
        and (response.status_code >= 500 or response.status_code == 429)
        and not (response.status_code == 429 and _body_error_code(response) in NO_RETRY_429_CODES)
        and not _final_canonical_5xx(response)
    ):
        stated = _stated_retry_after(response)
        if stated is not None and stated <= MAX_RETRY_AFTER_SLEEP:
            return False, stated
        if stated is None or not _aborts_on_long_stated_wait(response):
            return False, _retry_sleep(attempt)

    raise map_response_to_error(
        response.status_code,
        response.content,
        dict(response.headers),
    )


def _final_canonical_5xx(response: httpx.Response) -> bool:
    if response.status_code < 500:
        return False
    return failure_will_not_succeed_again(response.status_code, _json_or_none(response))


def _exhausted(last_exc: Exception | None, method: str, path: str) -> LenzAPIError:
    if last_exc:
        error = LenzAPIError(message=str(last_exc), cause=str(last_exc))
        error.__cause__ = last_exc
        return error
    return LenzAPIError(message=f"{method} {path} failed without diagnostic")


def _poll_timeout(
    layer_timeout: float | httpx.Timeout | NotGiven | None, client_timeout: httpx.Timeout, remaining: float
) -> httpx.Timeout | None:
    if remaining <= 0:
        return None
    own = client_timeout if isinstance(layer_timeout, NotGiven) else httpx.Timeout(layer_timeout)

    def cap(phase: float | None) -> float:
        return remaining if phase is None else min(phase, remaining)

    return httpx.Timeout(connect=cap(own.connect), read=cap(own.read), write=cap(own.write), pool=cap(own.pool))


def _note_unreadable(err: _E, unreadable: LenzInvalidResponseError | None) -> _E:
    if unreadable is None:
        return err
    err.message = f"{err.message}; the last poll's answer could not be read"
    err.cause = (
        "The last poll's answer could not be read (see __cause__), so whether the run is still going is unknown."
    )
    err.args = (err.message,)
    err.__cause__ = unreadable
    return err


def _review_job(
    review_id: str, timeout: float
) -> tuple[str, Callable[[Any], ReviewFull | None], Callable[[ReviewFull | None], Exception]]:
    def timed_out(last: ReviewFull | None) -> Exception:
        return ReviewTimeout(
            message=f"review_and_wait timed out after {timeout}s",
            cause="The review is still running server-side.",
            fix=f"Read it later with client.get_review('{review_id}').",
            doc_url="https://lenz.io/docs/quickstart",
            review_id=review_id,
            partial=last,
        )

    return (
        f"/reviews/{_segment(review_id, '_wait_review() needs a review_id.', 'review_id')}",
        lambda body: ReviewFull.model_validate(body) if _is_full_review_body(body, review_id) else None,
        timed_out,
    )


def _review_continuation_job(
    review_id: str, run_id: str, timeout: float
) -> tuple[str, dict[str, str], Callable[[Any], ReviewFull | None], Callable[[ReviewFull | None], Exception]]:
    def timed_out(last: ReviewFull | None) -> Exception:
        return ReviewTimeout(
            message=f"continue_review_and_wait timed out after {timeout}s",
            cause="The review continuation is still running server-side.",
            fix=f"Read it later with client.get_review('{review_id}', run_id='{run_id}').",
            doc_url="https://lenz.io/docs/quickstart",
            review_id=review_id,
            run_id=run_id,
            partial=last,
        )

    return (
        f"/reviews/{_segment(review_id, '_wait_review_continuation() needs a review_id.', 'review_id')}",
        {"run_id": run_id},
        lambda body: ReviewFull.model_validate(body) if _is_review_continuation_body(body, review_id, run_id) else None,
        timed_out,
    )


def _check_job(
    check_id: str, timeout: float
) -> tuple[str, Callable[[Any], Check | None], Callable[[Check | None], Exception]]:
    def timed_out(last: Check | None) -> Exception:
        return CheckTimeout(
            message=f"check_and_wait timed out after {timeout}s",
            cause="The check is still running server-side.",
            fix=f"Read it later with client.get_check('{check_id}').",
            doc_url="https://lenz.io/docs/quickstart",
            check_id=check_id,
            partial=last,
        )

    return (
        f"/checks/{_segment(check_id, '_wait_check() needs a check_id.', 'check_id')}",
        lambda body: Check.model_validate(body) if _is_check_body(body, check_id) else None,
        timed_out,
    )
