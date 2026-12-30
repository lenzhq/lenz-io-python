"""Synchronous HTTP client for the Lenz Accuracy Verification API (protocol ``2027-02-01``).

Canonical usage::

    from lenz_io import Lenz

    client = Lenz(api_key="lenz_...")
    review = client.review_and_wait("The EU AI Act entered into force on 1 August 2024.")
    for f in review.findings:
        if f.flagged:
            print(f.verifier, f.verdict, f.statement)

    extracted = client.extract(text=llm_output)
    checked = client.check_and_wait(
        items=[s.statement for s in extracted.statements[:20]],
        verifier="fact",
    )
"""

from __future__ import annotations

import copy
import logging
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import datetime
from typing import Any, TypeVar

import httpx
from typing_extensions import Self

from ._core import (
    _NO_OPTIONS,
    API_VERSION as API_VERSION,
    CHECK_TIMEOUT as CHECK_TIMEOUT,
    DEFAULT_BASE_URL as DEFAULT_BASE_URL,
    DEFAULT_MAX_RETRIES as DEFAULT_MAX_RETRIES,
    DEFAULT_TIMEOUT as DEFAULT_TIMEOUT,
    EXTRACT_TIMEOUT as EXTRACT_TIMEOUT,
    MAX_RETRY_AFTER_SLEEP as MAX_RETRY_AFTER_SLEEP,
    NOT_GIVEN as NOT_GIVEN,
    NOT_SENDABLE,
    RETRY_BACKOFF as RETRY_BACKOFF,
    REVIEW_POLL_DEFAULT as REVIEW_POLL_DEFAULT,
    REVIEW_POLL_FLOOR as REVIEW_POLL_FLOOR,
    URL_TIMEOUT_FLOOR as URL_TIMEOUT_FLOOR,
    NotGiven as NotGiven,
    _after_response,
    _after_transport_error,
    _already_deleted,
    _borrowed_user_agent,
    _call_key,
    _call_options,
    _CallOptions,
    _carrying_key,
    _check_failed,
    _check_job,
    _check_payload,
    _check_served_version,
    _check_started_by_conflict,
    _check_user_agent,
    _client_settings,
    _ClientOptions,
    _continuation_failed,
    _continuation_status,
    _continue_review_payload,
    _continue_started_by_conflict,
    _copy_api_key,
    _default_headers,
    _exhausted,
    _extract_payload,
    _first_page,
    _given,
    _is_check_body,
    _is_continue_accepted_body,
    _is_full_review_body,
    _job_key,
    _key_header,
    _list_certificates_params,
    _list_checks_params,
    _list_reviews_params,
    _names_the_continuation,
    _names_the_job,
    _no_key,
    _not_sendable,
    _optional_query_str,
    _page_size_kw,
    _poll_timeout as _core_poll_timeout,
    _prepare,
    _request_settings,
    _review_continuation_job,
    _review_failed,
    _review_job,
    _review_params,
    _review_payload,
    _review_started_by_conflict,
    _segment,
    _unexpected_answer,
    _unreadable_continuation_end,
    _user_agent,
    _wait_budget,
    _walk,
    _well_formed,
    _with_options_layer,
)
from ._polling import JobPoll, _Job
from ._shared import (
    _parse_content_disposition_filename,
    _prepare_extract_file_multipart,
    _prepare_review_file_multipart,
)
from .errors import LenzError, LenzUsageError
from .models import (
    Certificate,
    CertificateListPage,
    Check,
    CheckItemInput,
    CheckListPage,
    CheckVerifierKind,
    ExtractedClaims,
    ExtractedStatement,
    FileInput,
    Finding,
    FindingTriage,
    ReviewContinueAccepted,
    ReviewExport,
    ReviewExportFormat,
    ReviewFull,
    ReviewList,
    ReviewListItem,
    ReviewStarted,
    SuppliedSource,
    UncheckedItem,
    Usage,
    VerifierKind,
    _Body,
    _mark_replayed,
)

logger = logging.getLogger("lenz_io")

_Client = TypeVar("_Client", bound="Lenz")


class Lenz:
    """Top-level synchronous client for the Lenz Accuracy Verification API.

    Reads ``LENZ_API_KEY`` from the environment when ``api_key`` is omitted. An
    empty or whitespace-only ``api_key`` is treated as no key and never falls
    back to the environment. Surrounding ASCII whitespace is stripped; control
    characters or non-ASCII characters inside a key raise
    :class:`LenzInvalidKeyError` before any request is made.

    ``timeout`` with ``http_client=``: a ``timeout`` passed to ``Lenz()`` is
    sent on each request without mutating the borrowed client; when omitted,
    the borrowed client's timeout applies. On an SDK-owned client, the default
    is 30 s (:data:`DEFAULT_TIMEOUT`).

    ``user_agent`` replaces the SDK's ``User-Agent`` header on requests.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float | httpx.Timeout | NotGiven | None = NOT_GIVEN,
        max_retries: int = DEFAULT_MAX_RETRIES,
        http_client: httpx.Client | None = None,
        user_agent: str | None = None,
    ) -> None:
        given_timeout = timeout
        self._api_key, self._base_url, timeout, max_retries = _client_settings(
            api_key, base_url, timeout, max_retries, "Lenz()"
        )
        self._timeout = timeout
        self._max_retries = max_retries
        self._owns_client = http_client is None
        self._borrowed = http_client is not None
        self._send_timeout = self._borrowed and not isinstance(given_timeout, NotGiven)
        user_agent = _check_user_agent(user_agent, "Lenz()")
        self._user_agent = user_agent or None
        self._sdk_user_agent = user_agent or _user_agent()
        self._options = _ClientOptions()
        self._client = http_client or httpx.Client(
            timeout=httpx.Timeout(timeout), headers=_default_headers(self._sdk_user_agent)
        )

    # ── lifecycle ──

    def close(self) -> None:
        """Close the connection pool if this client created it. A client given
        ``http_client=`` leaves it open, and a copy made by :meth:`with_options`
        never closes the shared pool."""
        if self._owns_client:
            self._client.close()

    def with_options(
        self: _Client,
        *,
        timeout: float | httpx.Timeout | NotGiven | None = NOT_GIVEN,
        max_retries: int | NotGiven = NOT_GIVEN,
        extra_headers: Mapping[str, str | None] | None = None,
        api_key: str | NotGiven | None = NOT_GIVEN,
    ) -> _Client:
        """Return a shallow copy with overridden request options, sharing the
        underlying connection pool::

            fast = client.with_options(timeout=10, max_retries=0)
            fast.usage()

            traced = client.with_options(extra_headers={"X-Trace-Id": trace_id})
            traced.check(items=["..."])

        The copy shares the pool: ``close()`` and ``with`` on a copy do
        nothing, closing the original closes the pool for every copy, and a
        copy is as safe to share across threads as the client.
        """
        layer = _with_options_layer(self._options, timeout, max_retries, extra_headers)
        key = self._api_key if isinstance(api_key, NotGiven) else _copy_api_key(api_key)
        clone = copy.copy(self)
        clone._api_key = key
        clone._owns_client = False
        clone._options = layer
        return clone

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    # ── /extract ──

    def extract(
        self,
        *,
        text: str,
        language: str = "",
        focus: str = "",
        locate: bool | None = None,
        context: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        idempotency: bool = True,
        idempotency_key: str | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> ExtractedClaims:
        """Pull verifiable factual statements out of text or a public URL
        (``POST /extract``). Synchronous; 1 check per uncached call returning at
        least one statement (0 when empty or cached; 1,000 calls/account/day).

        ``context`` (optional, 1-1,500 characters after trimming): brief
        surrounding text for disambiguation only (not supported for URLs).
        ``language``: ISO 639-1 code or ``"auto"``.
        ``focus``: narrow extracted statements to a topic (max 300 chars).
        ``locate``: when ``True``, return only statements traced back to ``text``
        with character ``positions``.
        """
        _call_options(timeout, max_retries, extra_headers, "extract()")
        return self._extract(
            text=text,
            language=language,
            focus=focus,
            locate=locate,
            context=context,
            timeout=timeout,
            idempotency_key=_call_key(idempotency_key, idempotency),
            max_retries=max_retries,
            extra_headers=extra_headers,
        )

    def extract_file(
        self,
        file: FileInput,
        *,
        filename: str | None = None,
        content_type: str | None = None,
        language: str = "",
        focus: str = "",
        locate: bool | None = None,
        start_page: int | None = None,
        end_page: int | None = None,
        timeout: float | httpx.Timeout | None = None,
        idempotency: bool = True,
        idempotency_key: str | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> ExtractedClaims:
        """Pull verifiable factual statements from a Word (``.docx``), PDF
        (``.pdf``), image (``.png``, ``.jpg``, ``.webp``), or audio (``.mp3``,
        ``.m4a``, ``.wav``, ``.ogg``, ``.webm``) file (``POST /extract/file``).

        ``start_page`` / ``end_page`` (optional, PDF only): 1-indexed inclusive
        page bounds (1 to 300, ``start_page <= end_page``).
        """
        _call_options(timeout, max_retries, extra_headers, "extract_file()")
        return self._extract_file(
            file=file,
            filename=filename,
            content_type=content_type,
            language=language,
            focus=focus,
            locate=locate,
            start_page=start_page,
            end_page=end_page,
            timeout=timeout,
            idempotency_key=_call_key(idempotency_key, idempotency),
            max_retries=max_retries,
            extra_headers=extra_headers,
        )

    # ── /review ──

    def review(
        self,
        text: str,
        *,
        max_checks: int | None = None,
        verifiers: Sequence[VerifierKind] | None = None,
        suggest_edits: bool = False,
        language: str = "",
        webhook_url: str | None = None,
        visibility: str = "private",
        supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
        exclude_sources: Sequence[str] | None = None,
        context: str | None = None,
        idempotency_key: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
        idempotency: bool = True,
    ) -> ReviewStarted:
        """Start a document review (``POST /review``). Returns immediately with
        a :class:`ReviewStarted` receipt containing ``review_id``.

        ``text`` is the draft or one public http(s) URL.
        ``max_checks`` (optional, ``>= 1``; omit to check everything) caps total
        checks across all enabled verifiers.
        ``verifiers`` (optional): subset of ``fact``, ``citation``, ``math``,
        ``visual``, ``logic``, and ``reference``.
        ``suggest_edits=True`` populates ``finding.suggestion`` (``rewrite`` and
        character-offset ``edits``).
        """
        options = _call_options(timeout, max_retries, extra_headers, "review()")
        payload = _review_payload(
            text=text,
            max_checks=max_checks,
            verifiers=verifiers,
            suggest_edits=suggest_edits,
            language=language,
            webhook_url=webhook_url,
            visibility=visibility,
            supplied_sources=supplied_sources,
            exclude_sources=exclude_sources,
            context=context,
        )
        job_key = _job_key(idempotency_key, idempotency)
        headers = _key_header(job_key)
        body = self._recovering(
            _review_started_by_conflict,
            "POST",
            "/review",
            json=payload,
            headers=headers,
            conflict_settles=_names_the_job("review_id"),
            options=options,
        )
        if isinstance(body, ReviewStarted):
            return body
        with _carrying_key(job_key, unreadable=True):
            return ReviewStarted.model_validate(body)

    def get_review(
        self,
        review_id: str,
        *,
        triage: Sequence[FindingTriage] | None = None,
        run_id: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> ReviewFull:
        """Read a review (``GET /reviews/{review_id}``).

        Pass ``triage=["fix", "review"]`` to filter ``findings[]`` server-side,
        and ``run_id=...`` to report a specific continuation run in
        ``review.continuation``. Works without an API key for completed
        ``unlisted`` reviews.
        """
        options = _call_options(timeout, max_retries, extra_headers, "get_review()")
        rid = _segment(review_id, "get_review() needs a review_id.", "review_id")
        params = _review_params(triage, run_id)
        return ReviewFull.model_validate(
            self._request(
                "GET",
                f"/reviews/{rid}",
                params=params,
                auth_required=False,
                auth_optional=True,
                options=options,
            )
        )

    def list_reviews(
        self,
        *,
        page: int = 1,
        page_size: int | None = None,
        status: str | None = None,
        created_after: str | datetime | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> ReviewList:
        """One page of document reviews, newest first (``GET /reviews``)."""
        options = _call_options(timeout, max_retries, extra_headers, "list_reviews()")
        params = _list_reviews_params(
            page=page,
            page_size=page_size,
            status=status,
            created_after=created_after,
        )
        body = self._request("GET", "/reviews", params=params, options=options)
        return ReviewList.model_validate(body)

    def iter_reviews(
        self,
        *,
        page: int = 1,
        page_size: int | None = None,
        status: str | None = None,
        created_after: str | datetime | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> Iterator[ReviewListItem]:
        """Iterate lazily over document reviews, newest first::

        for item in client.iter_reviews(page_size=100):
            print(item.review_id, item.status)
        """
        options = _call_options(timeout, max_retries, extra_headers, "iter_reviews()")
        first = _first_page(page)
        _list_reviews_params(page=first, page_size=page_size, status=status, created_after=created_after)
        filter_kw: dict[str, Any] = {}
        if status is not None:
            filter_kw["status"] = status
        if created_after is not None:
            filter_kw["created_after"] = created_after
        return _walk(
            lambda n: self.list_reviews(page=n, **_page_size_kw(page_size), **filter_kw, **_given(options)),
            first,
        )

    def cancel_review(
        self,
        review_id: str,
        *,
        run_id: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> ReviewFull:
        """Stop an in-flight review or continuation (``POST /reviews/{review_id}/cancel``)."""
        options = _call_options(timeout, max_retries, extra_headers, "cancel_review()")
        rid = _segment(review_id, "cancel_review() needs a review_id.", "review_id")
        checked_run_id = _optional_query_str(run_id, "run_id")
        params = {"run_id": checked_run_id} if checked_run_id is not None else None
        path = f"/reviews/{rid}/cancel"
        body = self._request("POST", path, params=params, options=options)
        if not _is_full_review_body(body, review_id):
            raise _unexpected_answer("POST", path, body)
        return ReviewFull.model_validate(body)

    def continue_review(
        self,
        review_id: str,
        *,
        item_ids: Sequence[str] | None = None,
        verifiers: Sequence[VerifierKind] | None = None,
        max_checks: int | None = None,
        idempotency_key: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
        idempotency: bool = True,
    ) -> ReviewFull | ReviewContinueAccepted:
        """Check what a finished review left open (``POST /reviews/{review_id}/continue``).

        Returns :class:`ReviewContinueAccepted` (HTTP 202) when queued, or
        :class:`ReviewFull` (HTTP 200, 0 checks) when nothing eligible remains.
        """
        options = _call_options(timeout, max_retries, extra_headers, "continue_review()")
        rid = _segment(review_id, "continue_review() needs a review_id.", "review_id")
        payload = _continue_review_payload(
            item_ids=item_ids,
            verifiers=verifiers,
            max_checks=max_checks,
        )
        job_key = _job_key(idempotency_key, idempotency)
        headers = _key_header(job_key)
        path = f"/reviews/{rid}/continue"
        body = self._recovering(
            lambda exc: _continue_started_by_conflict(exc, review_id),
            "POST",
            path,
            json=payload,
            headers=headers,
            conflict_settles=_names_the_continuation(review_id),
            options=options,
        )
        if isinstance(body, ReviewContinueAccepted):
            return body
        with _carrying_key(job_key, unreadable=True):
            http_status = body.http_status if isinstance(body, _Body) else None
            if http_status == 202 or (
                http_status is None and isinstance(body, dict) and "continuation" in body and "status" not in body
            ):
                if not _is_continue_accepted_body(body, review_id):
                    raise _unexpected_answer("POST", path, body)
                return ReviewContinueAccepted.model_validate(body)
            if not _is_full_review_body(body, review_id):
                raise _unexpected_answer("POST", path, body)
            return ReviewFull.model_validate(body)

    def continue_review_and_wait(
        self,
        review_id: str,
        *,
        timeout: float = 600.0,
        on_update: Callable[[ReviewFull], None] | None = None,
        item_ids: Sequence[str] | None = None,
        verifiers: Sequence[VerifierKind] | None = None,
        max_checks: int | None = None,
        idempotency_key: str | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
        idempotency: bool = True,
    ) -> ReviewFull:
        """Continue a finished review via :meth:`continue_review` and poll until
        ``continuation.status`` is terminal. Returns the updated :class:`ReviewFull`."""
        timeout = _wait_budget(timeout, 600.0, "continue_review_and_wait()")
        options = _call_options(None, max_retries, extra_headers, "continue_review_and_wait()")
        key = _job_key(idempotency_key, idempotency)
        with _carrying_key(key):
            started = self.continue_review(
                review_id,
                item_ids=item_ids,
                verifiers=verifiers,
                max_checks=max_checks,
                idempotency_key=key,
                **_given(options),
                **_no_key(key is not None),
            )
            if isinstance(started, ReviewFull):
                return started
            run_id = started.continuation.run_id
            logger.info("Submitted review continuation: %s (run %s)", started.review_id, run_id)
            return self._wait_review_continuation(
                started.review_id,
                run_id,
                timeout=timeout,
                on_update=on_update,
                extra_headers=dict(options.headers),
                replayed=started.idempotent_replayed,
            )

    def delete_review(
        self,
        review_id: str,
        *,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> bool:
        """Delete an owned review (``DELETE /reviews/{review_id}``). Idempotent
        (returns ``True`` on 200 or 404)."""
        options = _call_options(timeout, max_retries, extra_headers, "delete_review()")
        rid = _segment(review_id, "delete_review() needs a review_id.", "review_id")
        self._recovering(_already_deleted, "DELETE", f"/reviews/{rid}", options=options)
        return True

    def review_and_wait(
        self,
        text: str,
        *,
        timeout: float = 600.0,
        on_update: Callable[[ReviewFull], None] | None = None,
        max_checks: int | None = None,
        verifiers: Sequence[VerifierKind] | None = None,
        suggest_edits: bool = False,
        language: str = "",
        webhook_url: str | None = None,
        visibility: str = "private",
        supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
        exclude_sources: Sequence[str] | None = None,
        context: str | None = None,
        idempotency_key: str | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
        idempotency: bool = True,
    ) -> ReviewFull:
        """Start a review via :meth:`review` and poll until it completes.

        Raises :class:`ReviewFailed` on ``failed`` or ``cancelled``, and
        :class:`ReviewTimeout` when ``timeout`` expires.
        """
        timeout = _wait_budget(timeout, 600.0, "review_and_wait()")
        options = _call_options(None, max_retries, extra_headers, "review_and_wait()")
        key = _job_key(idempotency_key, idempotency)
        with _carrying_key(key):
            call_kw: dict[str, Any] = {}
            if max_checks is not None:
                call_kw["max_checks"] = max_checks
            if verifiers is not None:
                call_kw["verifiers"] = verifiers
            if supplied_sources is not None:
                call_kw["supplied_sources"] = supplied_sources
            if exclude_sources is not None:
                call_kw["exclude_sources"] = exclude_sources
            if context is not None:
                call_kw["context"] = context
            started = self.review(
                text,
                suggest_edits=suggest_edits,
                language=language,
                webhook_url=webhook_url,
                visibility=visibility,
                idempotency_key=key,
                **_given(options),
                **_no_key(key is not None),
                **call_kw,
            )
            logger.info("Submitted review: %s", started.review_id)
            return self._wait_review(
                started.review_id,
                timeout=timeout,
                on_update=on_update,
                extra_headers=dict(options.headers),
                replayed=started.idempotent_replayed,
            )

    def wait_for_review(
        self,
        review_id: str,
        *,
        run_id: str | None = None,
        timeout: float = 600.0,
        on_update: Callable[[ReviewFull], None] | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> ReviewFull:
        """Poll an existing review, or one continuation (``run_id=``), until terminal."""
        timeout = _wait_budget(timeout, 600.0, "wait_for_review()")
        options = _call_options(None, None, extra_headers, "wait_for_review()")
        checked_run_id = _optional_query_str(run_id, "run_id")
        if checked_run_id is not None:
            return self._wait_review_continuation(
                review_id,
                checked_run_id,
                timeout=timeout,
                on_update=on_update,
                extra_headers=dict(options.headers),
            )
        return self._wait_review(
            review_id,
            timeout=timeout,
            on_update=on_update,
            extra_headers=dict(options.headers),
        )

    def review_file(
        self,
        file: FileInput,
        *,
        filename: str | None = None,
        content_type: str | None = None,
        max_checks: int | None = None,
        verifiers: Sequence[VerifierKind] | None = None,
        suggest_edits: bool | None = None,
        language: str = "",
        webhook_url: str | None = None,
        visibility: str = "private",
        supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
        exclude_sources: Sequence[str] | None = None,
        start_page: int | None = None,
        end_page: int | None = None,
        idempotency_key: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
        idempotency: bool = True,
    ) -> ReviewStarted:
        """Submit a Word (``.docx``), PDF (``.pdf``), image (``.png``, ``.jpg``,
        ``.webp``), or audio (``.mp3``, ``.m4a``, ``.wav``, ``.ogg``, ``.webm``)
        file for review (``POST /review/file``)."""
        options = _call_options(timeout, max_retries, extra_headers, "review_file()")
        files, data = _prepare_review_file_multipart(
            file,
            filename=filename,
            content_type=content_type,
            max_checks=max_checks,
            verifiers=verifiers,
            suggest_edits=suggest_edits,
            language=language,
            webhook_url=webhook_url,
            visibility=visibility,
            supplied_sources=supplied_sources,
            exclude_sources=exclude_sources,
            start_page=start_page,
            end_page=end_page,
        )
        job_key = _job_key(idempotency_key, idempotency)
        headers = _key_header(job_key)
        resolved_mime = str(files["file"][2])
        lower_fn = str(files["file"][0]).lower()
        is_audio = resolved_mime.startswith("audio/") or lower_fn.endswith((".mp3", ".m4a", ".wav", ".ogg", ".webm"))
        is_image = resolved_mime.startswith("image/") or lower_fn.endswith((".png", ".jpg", ".jpeg", ".webp"))
        floor = EXTRACT_TIMEOUT if is_audio else (URL_TIMEOUT_FLOOR if is_image else None)
        body = self._recovering(
            _review_started_by_conflict,
            "POST",
            "/review/file",
            files=files,
            data=data,
            headers=headers,
            conflict_settles=_names_the_job("review_id"),
            options=options,
            floor=floor,
        )
        if isinstance(body, ReviewStarted):
            return body
        with _carrying_key(job_key, unreadable=True):
            return ReviewStarted.model_validate(body)

    def review_file_and_wait(
        self,
        file: FileInput,
        *,
        filename: str | None = None,
        content_type: str | None = None,
        timeout: float = 600.0,
        on_update: Callable[[ReviewFull], None] | None = None,
        max_checks: int | None = None,
        verifiers: Sequence[VerifierKind] | None = None,
        suggest_edits: bool | None = None,
        language: str = "",
        webhook_url: str | None = None,
        visibility: str = "private",
        supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
        exclude_sources: Sequence[str] | None = None,
        start_page: int | None = None,
        end_page: int | None = None,
        idempotency_key: str | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
        idempotency: bool = True,
    ) -> ReviewFull:
        """Submit a file via :meth:`review_file` and poll until it completes."""
        timeout = _wait_budget(timeout, 600.0, "review_file_and_wait()")
        options = _call_options(None, max_retries, extra_headers, "review_file_and_wait()")
        key = _job_key(idempotency_key, idempotency)
        with _carrying_key(key):
            call_kw: dict[str, Any] = {}
            if max_checks is not None:
                call_kw["max_checks"] = max_checks
            if verifiers is not None:
                call_kw["verifiers"] = verifiers
            if exclude_sources is not None:
                call_kw["exclude_sources"] = exclude_sources
            started = self.review_file(
                file,
                filename=filename,
                content_type=content_type,
                suggest_edits=suggest_edits,
                language=language,
                webhook_url=webhook_url,
                visibility=visibility,
                supplied_sources=supplied_sources,
                start_page=start_page,
                end_page=end_page,
                idempotency_key=key,
                **_given(options),
                **_no_key(key is not None),
                **call_kw,
            )
            logger.info("Submitted file review: %s", started.review_id)
            return self._wait_review(
                started.review_id,
                timeout=timeout,
                on_update=on_update,
                extra_headers=dict(options.headers),
                replayed=started.idempotent_replayed,
            )

    def export_review(
        self,
        review_id: str,
        *,
        format: ReviewExportFormat | str = "docx",
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> ReviewExport:
        """Export an annotated document for a completed review
        (``GET /reviews/{review_id}/export?format=docx|pdf``)."""
        fmt = format.strip().lower() if isinstance(format, str) else ""
        if not fmt:
            raise LenzUsageError("format must be a non-empty string.", code="invalid_argument", param="format")
        options = _call_options(timeout, max_retries, extra_headers, "export_review()")
        rid = _segment(review_id, "export_review() needs a review_id.", "review_id")
        path = f"/reviews/{rid}/export"
        response = self._request_bytes("GET", path, params={"format": fmt}, options=options)
        raw_bytes = response.content
        if fmt == "docx" and (len(raw_bytes) < 4 or raw_bytes[:4] != b"PK\x03\x04"):
            raise _unexpected_answer("GET", path, response.text[:200])
        if fmt == "pdf" and (len(raw_bytes) < 5 or raw_bytes[:5] != b"%PDF-"):
            raise _unexpected_answer("GET", path, response.text[:200])
        content_type = response.headers.get("content-type", "application/octet-stream").split(";")[0].strip()
        source = response.headers.get("x-lenz-export-source", "").strip().lower() or None
        fn = _parse_content_disposition_filename(response.headers.get("content-disposition"), f"lenz-check-{rid}.{fmt}")
        return ReviewExport(
            data=raw_bytes,
            filename=fn,
            content_type=content_type,
            format=fmt,
            source=source,
            http_status=response.status_code,
        )

    # ── /check & /certificates ──

    def check(
        self,
        statement: str
        | Sequence[str | CheckItemInput | dict[str, Any] | ExtractedStatement | UncheckedItem | Finding]
        | None = None,
        *,
        items: Sequence[CheckItemInput | dict[str, Any] | ExtractedStatement | UncheckedItem | Finding | str]
        | None = None,
        statements: Sequence[str | CheckItemInput | dict[str, Any] | ExtractedStatement | UncheckedItem | Finding]
        | None = None,
        verifier: CheckVerifierKind | str = "fact",
        suggest_edits: bool | None = None,
        context: str | None = None,
        supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
        exclude_sources: Sequence[str] | None = None,
        language: str = "",
        visibility: str = "",
        webhook_url: str | None = None,
        wait: bool | None = None,
        idempotency_key: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
        idempotency: bool = True,
    ) -> Check:
        """Run a verifier (``fact`` or ``citation``) on 1 to 20 structured items
        (``POST /check``) and return unified ``findings[]``.

        For whole-document verifiers (``math``, ``visual``, ``logic``,
        ``reference``), use :meth:`review` or :meth:`review_file` with
        ``verifiers=[...]``. To continue items a review left open, use
        :meth:`continue_review`.
        """
        options = _call_options(timeout, max_retries, extra_headers, "check()")
        payload = _check_payload(
            statement=statement,
            items=items,
            statements=statements,
            verifier=verifier,
            suggest_edits=suggest_edits,
            context=context,
            supplied_sources=supplied_sources,
            exclude_sources=exclude_sources,
            language=language,
            visibility=visibility,
            webhook_url=webhook_url,
            wait=wait,
        )
        job_key = _job_key(idempotency_key, idempotency)
        headers = _key_header(job_key)
        body = self._recovering(
            _check_started_by_conflict,
            "POST",
            "/check",
            json=payload,
            headers=headers,
            conflict_settles=_names_the_job("check_id"),
            options=options,
            floor=CHECK_TIMEOUT,
        )
        if isinstance(body, Check):
            return body
        with _carrying_key(job_key, unreadable=True):
            return Check.model_validate(body)

    def list_checks(
        self,
        *,
        page: int = 1,
        page_size: int | None = 20,
        verifier: str | None = None,
        review_id: str | None = None,
        status: str | None = None,
        created_after: str | datetime | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> CheckListPage:
        """List checks on your account, newest first (``GET /checks``)."""
        options = _call_options(timeout, max_retries, extra_headers, "list_checks()")
        params = _list_checks_params(
            page=page,
            page_size=page_size,
            verifier=verifier,
            review_id=review_id,
            status=status,
            created_after=created_after,
        )
        body = self._request("GET", "/checks", params=params, options=options)
        return CheckListPage.model_validate(body)

    def get_check(
        self,
        check_id: str,
        *,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> Check:
        """Read a check (``GET /checks/{check_id}``)."""
        options = _call_options(timeout, max_retries, extra_headers, "get_check()")
        cid = _segment(check_id, "get_check() needs a check_id.", "check_id")
        return Check.model_validate(self._request("GET", f"/checks/{cid}", options=options))

    def cancel_check(
        self,
        check_id: str,
        *,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> Check:
        """Stop an in-flight check (``POST /checks/{check_id}/cancel``)."""
        options = _call_options(timeout, max_retries, extra_headers, "cancel_check()")
        cid = _segment(check_id, "cancel_check() needs a check_id.", "check_id")
        path = f"/checks/{cid}/cancel"
        body = self._request("POST", path, options=options)
        if not _is_check_body(body, check_id):
            raise _unexpected_answer("POST", path, body)
        return Check.model_validate(body)

    def delete_check(
        self,
        check_id: str,
        *,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> bool:
        """Delete an owned check (``DELETE /checks/{check_id}``). Idempotent
        (returns ``True`` on 200 or 404)."""
        options = _call_options(timeout, max_retries, extra_headers, "delete_check()")
        cid = _segment(check_id, "delete_check() needs a check_id.", "check_id")
        self._recovering(_already_deleted, "DELETE", f"/checks/{cid}", options=options)
        return True

    def list_certificates(
        self,
        *,
        page: int = 1,
        page_size: int | None = 20,
        status: str | None = None,
        review_id: str | None = None,
        check_id: str | None = None,
        created_after: str | datetime | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> CertificateListPage:
        """List Covered Verification warranty certificates held by your account
        (``GET /certificates``)."""
        options = _call_options(timeout, max_retries, extra_headers, "list_certificates()")
        params = _list_certificates_params(
            page=page,
            page_size=page_size,
            status=status,
            review_id=review_id,
            check_id=check_id,
            created_after=created_after,
        )
        body = self._request("GET", "/certificates", params=params, options=options)
        return CertificateListPage.model_validate(body)

    def get_certificate(
        self,
        certificate_id: str,
        *,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> Certificate:
        """Download a Covered Verification warranty certificate by ID
        (``GET /certificates/{certificate_id}``)."""
        options = _call_options(timeout, max_retries, extra_headers, "get_certificate()")
        cid = _segment(certificate_id, "get_certificate() needs a certificate_id.", "certificate_id")
        body = self._request("GET", f"/certificates/{cid}", options=options)
        return Certificate.model_validate(body)

    def check_and_wait(
        self,
        statement: str
        | Sequence[str | CheckItemInput | dict[str, Any] | ExtractedStatement | UncheckedItem | Finding]
        | None = None,
        *,
        timeout: float = 600.0,
        on_update: Callable[[Check], None] | None = None,
        items: Sequence[CheckItemInput | dict[str, Any] | ExtractedStatement | UncheckedItem | Finding | str]
        | None = None,
        statements: Sequence[str | CheckItemInput | dict[str, Any] | ExtractedStatement | UncheckedItem | Finding]
        | None = None,
        verifier: CheckVerifierKind | str = "fact",
        suggest_edits: bool | None = None,
        context: str | None = None,
        supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
        exclude_sources: Sequence[str] | None = None,
        language: str = "",
        visibility: str = "",
        webhook_url: str | None = None,
        wait: bool | None = None,
        idempotency_key: str | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
        idempotency: bool = True,
    ) -> Check:
        """Submit a check via :meth:`check` and poll until it completes.

        Raises :class:`CheckFailed` on ``failed`` or ``cancelled``, and
        :class:`CheckTimeout` when ``timeout`` expires.
        """
        timeout = _wait_budget(timeout, 600.0, "check_and_wait()")
        options = _call_options(None, max_retries, extra_headers, "check_and_wait()")
        key = _job_key(idempotency_key, idempotency)
        with _carrying_key(key):
            call_kw: dict[str, Any] = {}
            if suggest_edits is not None:
                call_kw["suggest_edits"] = suggest_edits
            if context is not None:
                call_kw["context"] = context
            if supplied_sources is not None:
                call_kw["supplied_sources"] = supplied_sources
            if exclude_sources is not None:
                call_kw["exclude_sources"] = exclude_sources
            started = self.check(
                statement,
                items=items,
                statements=statements,
                verifier=verifier,
                language=language,
                visibility=visibility,
                webhook_url=webhook_url,
                wait=wait,
                idempotency_key=key,
                **_given(options),
                **_no_key(key is not None),
                **call_kw,
            )
            if started.status == "completed":
                return started
            if started.status in ("failed", "cancelled"):
                raise _check_failed(started)
            logger.info("Submitted check: %s", started.check_id)
            return self._wait_check(
                started.check_id,
                timeout=timeout,
                on_update=on_update,
                extra_headers=dict(options.headers),
                replayed=started.idempotent_replayed,
            )

    # ── account ──

    def usage(
        self,
        *,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> Usage:
        """Account plan, unified check balance (``credits`` on the wire),
        per-capability costs, and daily ``/extract`` quota (``GET /me/usage``)."""
        options = _call_options(timeout, max_retries, extra_headers, "usage()")
        body = self._request("GET", "/me/usage", options=options)
        return Usage.model_validate(body)

    # ── polling helpers ──

    def _wait_check(
        self,
        check_id: str,
        *,
        timeout: float,
        on_update: Callable[[Check], None] | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
        replayed: bool = False,
    ) -> Check:
        path, parse, timed_out = _check_job(check_id, timeout)
        return self._wait_job(
            path,
            timeout=timeout,
            on_update=on_update,
            parse=parse,
            failed=_check_failed,
            timed_out=timed_out,
            options=_call_options(None, None, extra_headers, "check_and_wait()"),
            replayed=replayed,
        )

    def _wait_review(
        self,
        review_id: str,
        *,
        timeout: float,
        on_update: Callable[[ReviewFull], None] | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
        replayed: bool = False,
    ) -> ReviewFull:
        path, parse, timed_out = _review_job(review_id, timeout)
        return self._wait_job(
            path,
            timeout=timeout,
            on_update=on_update,
            parse=parse,
            failed=_review_failed,
            timed_out=timed_out,
            options=_call_options(None, None, extra_headers, "review_and_wait()"),
            replayed=replayed,
        )

    def _wait_review_continuation(
        self,
        review_id: str,
        run_id: str,
        *,
        timeout: float,
        on_update: Callable[[ReviewFull], None] | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
        replayed: bool = False,
    ) -> ReviewFull:
        path, params, parse, timed_out = _review_continuation_job(review_id, run_id, timeout)
        return self._wait_job(
            path,
            params=params,
            timeout=timeout,
            on_update=on_update,
            parse=parse,
            failed=_continuation_failed,
            timed_out=timed_out,
            status_of=_continuation_status,
            unreadable_end=lambda exc: _unreadable_continuation_end(exc, review_id, run_id),
            options=_call_options(None, None, extra_headers, "continue_review_and_wait()"),
            replayed=replayed,
        )

    def _wait_job(
        self,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        timeout: float,
        on_update: Callable[[_Job], None] | None,
        parse: Callable[[Any], _Job | None],
        failed: Callable[[_Job], Exception],
        timed_out: Callable[[_Job | None], Exception],
        status_of: Callable[[_Job], str] | None = None,
        unreadable_end: Callable[[Exception], bool] | None = None,
        options: _CallOptions = _NO_OPTIONS,
        replayed: bool = False,
    ) -> _Job:
        poll = JobPoll(
            path,
            timeout,
            time.monotonic(),
            parse=parse,
            failed=failed,
            timed_out=timed_out,
            status_of=status_of,
            unreadable_end=unreadable_end,
        )
        while True:
            remaining = poll.before_poll(time.monotonic())
            job: _Job | None
            try:
                body = self._request(
                    "GET",
                    path,
                    params=dict(params) if params is not None else None,
                    max_retries=0,
                    timeout=self._poll_timeout(remaining),
                    options=options,
                )
                job = poll.read(body)
            except Exception as exc:
                if poll.failed(exc):
                    raise
                job = None
            if job is not None:
                if replayed:
                    _mark_replayed(job)
                if poll.changed(job) and on_update is not None:
                    try:
                        on_update(job.model_copy(deep=True))
                    except Exception:
                        logger.debug("on_update callback raised for %s", path, exc_info=True)
                if poll.settle(job):
                    return job
            time.sleep(poll.next_sleep(time.monotonic()))

    def _poll_timeout(self, remaining: float) -> httpx.Timeout | None:
        return _core_poll_timeout(self._options.timeout, self._client_timeout(), remaining)

    def _client_timeout(self) -> httpx.Timeout:
        return httpx.Timeout(self._timeout) if self._send_timeout else self._client.timeout

    def _extract(
        self,
        *,
        text: str,
        language: str = "",
        focus: str = "",
        locate: bool | None = None,
        context: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        idempotency_key: str | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> ExtractedClaims:
        options = _call_options(timeout, max_retries, extra_headers, "extract()")
        payload = _extract_payload(text=text, language=language, focus=focus, locate=locate, context=context)
        headers = _key_header(idempotency_key)
        with _carrying_key(idempotency_key, unreadable=True):
            body = self._request(
                "POST", "/extract", json=payload, headers=headers, options=options, floor=EXTRACT_TIMEOUT
            )
            return ExtractedClaims.model_validate(body)

    def _extract_file(
        self,
        *,
        file: FileInput,
        filename: str | None = None,
        content_type: str | None = None,
        language: str = "",
        focus: str = "",
        locate: bool | None = None,
        start_page: int | None = None,
        end_page: int | None = None,
        timeout: float | httpx.Timeout | None = None,
        idempotency_key: str | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> ExtractedClaims:
        options = _call_options(timeout, max_retries, extra_headers, "extract_file()")
        files, data = _prepare_extract_file_multipart(
            file,
            filename=filename,
            content_type=content_type,
            language=language,
            focus=focus,
            locate=locate,
            start_page=start_page,
            end_page=end_page,
        )
        headers = _key_header(idempotency_key)
        resolved_mime = str(files["file"][2])
        lower_fn = str(files["file"][0]).lower()
        is_audio = resolved_mime.startswith("audio/") or lower_fn.endswith((".mp3", ".m4a", ".wav", ".ogg", ".webm"))
        floor = 240.0 if is_audio else EXTRACT_TIMEOUT
        with _carrying_key(idempotency_key, unreadable=True):
            body = self._request(
                "POST", "/extract/file", files=files, data=data, headers=headers, options=options, floor=floor
            )
            return ExtractedClaims.model_validate(body)

    # ── HTTP plumbing ──

    def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        auth_required: bool = True,
        auth_optional: bool = False,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        conflict_settles: Callable[[Any], bool] | None = None,
        options: _CallOptions = _NO_OPTIONS,
        floor: float | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        key = (headers or {}).get("Idempotency-Key") or None
        if kwargs.get("files") is not None or kwargs.get("data") is not None:
            with _carrying_key(key, unreadable=True):
                return self._request_multipart(
                    method,
                    path,
                    files=kwargs.get("files"),
                    data=kwargs.get("data"),
                    headers=headers,
                    auth_required=auth_required,
                    auth_optional=auth_optional,
                    timeout=timeout,
                    max_retries=max_retries,
                    conflict_settles=conflict_settles,
                    options=options,
                    floor=floor,
                )
        resolved, retries, option_headers = _request_settings(
            options,
            self._options,
            self._client_timeout(),
            self._max_retries,
            floor,
            timeout,
            max_retries,
            self._send_timeout,
        )
        with _carrying_key(key, unreadable=True):
            return self._send(
                method,
                path,
                json=json,
                params=params,
                headers=headers,
                option_headers=option_headers,
                auth_required=auth_required,
                auth_optional=auth_optional,
                timeout=resolved,
                retries=retries,
                conflict_settles=conflict_settles,
            )

    def _send(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None,
        params: dict[str, Any] | None,
        headers: dict[str, str] | None,
        option_headers: Sequence[tuple[str, str]],
        auth_required: bool,
        auth_optional: bool,
        timeout: httpx.Timeout | None,
        retries: int,
        conflict_settles: Callable[[Any], bool] | None,
    ) -> dict[str, Any]:
        json, params = _well_formed(json), _well_formed(params)
        url, req_headers, req_timeout = _prepare(
            api_key=self._api_key,
            base_url=self._base_url,
            path=path,
            headers=headers,
            option_headers=option_headers,
            auth_required=auth_required,
            auth_optional=auth_optional,
            timeout=timeout,
            has_body=json is not None,
            user_agent=(
                _borrowed_user_agent(self._client.headers, self._user_agent, self._sdk_user_agent)
                if self._borrowed
                else None
            ),
        )
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                response = self._client.request(
                    method, url, json=json, params=params, headers=req_headers, timeout=req_timeout
                )
            except NOT_SENDABLE as exc:
                raise _not_sendable(exc, method, path) from exc
            except httpx.TransportError as exc:
                last_exc = exc
                time.sleep(_after_transport_error(exc, attempt, retries, method, path))
                continue
            done, value = _after_response(response, attempt, retries, method, path, req_headers, conflict_settles)
            if done:
                return value  # type: ignore[return-value]
            time.sleep(value)
        raise _exhausted(last_exc, method, path)

    def _recovering(self, recover: Callable[[LenzError], Any], method: str, path: str, **kwargs: Any) -> Any:
        try:
            return self._request(method, path, **kwargs)
        except LenzError as exc:
            settled = recover(exc)
            if settled is None:
                raise
            return settled

    def _request_multipart(
        self,
        method: str,
        path: str,
        *,
        files: Any = None,
        data: Any = None,
        headers: dict[str, str] | None = None,
        auth_required: bool = True,
        auth_optional: bool = False,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        conflict_settles: Callable[[Any], bool] | None = None,
        options: _CallOptions = _NO_OPTIONS,
        floor: float | None = None,
    ) -> dict[str, Any]:
        resolved, retries, option_headers = _request_settings(
            options,
            self._options,
            self._client_timeout(),
            self._max_retries,
            floor,
            timeout,
            max_retries,
            self._send_timeout,
        )
        url, req_headers, req_timeout = _prepare(
            api_key=self._api_key,
            base_url=self._base_url,
            path=path,
            headers=headers,
            option_headers=option_headers,
            auth_required=auth_required,
            auth_optional=auth_optional,
            timeout=resolved,
            has_body=False,
            user_agent=(
                _borrowed_user_agent(self._client.headers, self._user_agent, self._sdk_user_agent)
                if self._borrowed
                else None
            ),
        )
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                response = self._client.request(
                    method, url, files=files, data=data, headers=req_headers, timeout=req_timeout
                )
            except NOT_SENDABLE as exc:
                raise _not_sendable(exc, method, path) from exc
            except httpx.TransportError as exc:
                last_exc = exc
                time.sleep(_after_transport_error(exc, attempt, retries, method, path))
                continue
            done, value = _after_response(response, attempt, retries, method, path, req_headers, conflict_settles)
            if done:
                return value  # type: ignore[return-value]
            time.sleep(value)
        raise _exhausted(last_exc, method, path)

    def _request_bytes(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        auth_required: bool = True,
        auth_optional: bool = False,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        options: _CallOptions = _NO_OPTIONS,
    ) -> httpx.Response:
        resolved, retries, option_headers = _request_settings(
            options,
            self._options,
            self._client_timeout(),
            self._max_retries,
            None,
            timeout,
            max_retries,
            self._send_timeout,
        )
        url, req_headers, req_timeout = _prepare(
            api_key=self._api_key,
            base_url=self._base_url,
            path=path,
            headers=headers,
            option_headers=option_headers,
            auth_required=auth_required,
            auth_optional=auth_optional,
            timeout=resolved,
            has_body=False,
            user_agent=(
                _borrowed_user_agent(self._client.headers, self._user_agent, self._sdk_user_agent)
                if self._borrowed
                else None
            ),
        )
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                response = self._client.request(method, url, params=params, headers=req_headers, timeout=req_timeout)
            except NOT_SENDABLE as exc:
                raise _not_sendable(exc, method, path) from exc
            except httpx.TransportError as exc:
                last_exc = exc
                time.sleep(_after_transport_error(exc, attempt, retries, method, path))
                continue

            _check_served_version(response)
            if response.status_code == 200:
                return response

            done, value = _after_response(response, attempt, retries, method, path, req_headers, None)
            if done:
                raise _unexpected_answer(method, path, response.text[:200])
            time.sleep(value)
        raise _exhausted(last_exc, method, path)


__all__ = [
    "API_VERSION",
    "DEFAULT_BASE_URL",
    "NOT_GIVEN",
    "Lenz",
    "NotGiven",
]
