"""Shared pure poll state for async jobs (reviews, continuations, and checks)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, Generic, TypeVar
from urllib.parse import unquote

from ._core import (
    MAX_RETRY_AFTER_SLEEP,
    REVIEW_POLL_DEFAULT,
    REVIEW_POLL_FLOOR,
    _note_unreadable,
)
from .errors import (
    LenzAPIError,
    LenzConnectionError,
    LenzError,
    LenzInvalidResponseError,
    LenzRateLimitError,
)
from .models import Check, ReviewFull

logger = logging.getLogger("lenz_io")

_Job = TypeVar("_Job", ReviewFull, Check)

_JOB_TERMINAL_STATUSES = ("completed", "failed", "cancelled")


def _never_sendable(exc: Exception) -> bool:
    return isinstance(exc, LenzConnectionError) and exc.retryable is False


def _unreadable_end(exc: Exception, terminal: tuple[str, ...], job: tuple[str, str] | None = None) -> bool:
    if not isinstance(exc, LenzInvalidResponseError):
        return False
    body = exc.body if isinstance(exc.body, dict) else {}
    if job is not None and body.get(job[0]) != job[1]:
        return False
    return body.get("status") in terminal


def _job_of(path: str) -> tuple[str, str] | None:
    kind, _, segment = path.strip("/").partition("/")
    field = {"reviews": "review_id", "checks": "check_id"}.get(kind)
    return (field, unquote(segment)) if field else None


class JobPoll(Generic[_Job]):
    """Pure state machine for polling a review, continuation, or check until terminal."""

    def __init__(
        self,
        path: str,
        timeout: float,
        now: float,
        *,
        parse: Callable[[Any], _Job | None],
        failed: Callable[[_Job], Exception],
        timed_out: Callable[[_Job | None], Exception],
        status_of: Callable[[_Job], str] | None = None,
        unreadable_end: Callable[[Exception], bool] | None = None,
    ) -> None:
        self.path = path
        self.deadline = now + timeout
        self.last: _Job | None = None
        self._last_dump: dict[str, Any] | None = None
        self._first = timeout <= 0
        self._parse: Callable[[Any], _Job | None] = parse
        self._failed: Callable[[_Job], Exception] = failed
        self._timed_out: Callable[[_Job | None], Exception] = timed_out
        self._status_of: Callable[[_Job], str] = status_of or (lambda job: job.status)
        self._unreadable_end: Callable[[Exception], bool] = unreadable_end or (
            lambda exc: _unreadable_end(exc, _JOB_TERMINAL_STATUSES, _job_of(self.path))
        )
        self._stated_wait: float | None = None
        self.unreadable: LenzInvalidResponseError | None = None

    def _timeout(self) -> Exception:
        err = self._timed_out(self.last)
        return _note_unreadable(err, self.unreadable) if isinstance(err, LenzError) else err

    def before_poll(self, now: float) -> float:
        self._stated_wait = None
        remaining = self.deadline - now
        if remaining <= 0 and not self._first:
            raise self._timeout()
        self._first = False
        return remaining

    def read(self, body: Any) -> _Job:
        job = self._parse(body)
        if job is None:
            raise ValueError("not this job's body")
        self.unreadable = None
        return job

    def failed(self, exc: Exception) -> bool:
        if isinstance(exc, UnicodeEncodeError) or _never_sendable(exc) or self._unreadable_end(exc):
            return True
        if isinstance(exc, LenzInvalidResponseError):
            self.unreadable = exc
        if isinstance(exc, ValueError):
            logger.debug("unreadable body for %s", self.path, exc_info=True)
            return False
        if isinstance(exc, (LenzAPIError, LenzRateLimitError)):
            if exc.retryable is False:
                return True
            wait = getattr(exc, "retry_after", None)
            self._stated_wait = float(min(wait, MAX_RETRY_AFTER_SLEEP)) if isinstance(wait, int) and wait > 0 else None
            return False
        return True

    def changed(self, job: _Job) -> bool:
        dump = job.model_dump()
        if dump != self._last_dump:
            self._last_dump = dump
            return True
        return False

    def settle(self, job: _Job) -> bool:
        self.last = job
        status = self._status_of(job)
        if status == "completed":
            return True
        if status in ("failed", "cancelled"):
            raise self._failed(job)
        return False

    def next_sleep(self, now: float) -> float:
        remaining = self.deadline - now
        if remaining <= 0:
            raise self._timeout()
        if self._stated_wait is not None:
            sleep_for = max(REVIEW_POLL_FLOOR, self._stated_wait)
        else:
            hint = self.last.poll_after_seconds if self.last is not None else None
            sleep_for = REVIEW_POLL_DEFAULT if hint is None else max(REVIEW_POLL_FLOOR, float(hint))
        return min(sleep_for, remaining)
