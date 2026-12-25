"""Public Lenz client — the ergonomic top-level surface.

Multi-language SDK convention:
* Request methods (review, extract, check, assess, verify, …) take ``language=''``
  as their default. Sending an empty string means "do NOT include the
  field in the request body" — preserves byte-identical behavior for
  existing English callers. Set ``language='es'`` (or any of the 39
  supported codes) to receive prose fields in that language. ``review``
  (and ``review_and_wait``), ``extract``, ``check`` (and ``check_and_wait``),
  ``assess``, and ``verify`` (and ``verify_and_wait``) also take
  ``language='auto'``: the answer comes back in the language of the submitted
  text (one language for a whole review). ``extract`` reports the language it
  chose in ``language`` on its result. The other methods take the codes only.
* Response models (``Verification``, ``AssessClaim``, ``VerificationListItem``)
  expose ``language`` populated by the server. Verdict / status
  enum values stay English regardless of language; only free-form prose
  (atomic_claim, executive_summary, audit text) follows the request.
* Mixing the two (e.g. ``language='en'`` on a request) would send an
  extra ``"language": "en"`` key on every English call — breaks the
  byte-identical English path. The empty-default-then-omit convention
  exists precisely to avoid that.

Shape (three canonical calls — ``review``, ``extract``, ``check`` — plus the
supporting reads and earlier single-purpose calls):

    from lenz_io import Lenz
    client = Lenz(api_key="lenz_...")

    # Canonical surface
    review = client.review_and_wait(text=draft)            # whole document across all six verifiers
    out = client.extract(text="...")                       # pull verifiable statements out of text
    checked = client.check_and_wait(                       # one verifier on 1-20 items
        verifier="fact",
        items=[s.statement for s in out.statements[:20]],
    )

    # Review without waiting
    started = client.review(draft)                         # returns a review_id
    review = client.get_review(started.review_id)          # ReviewFull; view="issues" → ReviewIssues

    # Earlier single-purpose calls (still supported)
    r = client.assess(claim="...")
    v = client.verify_and_wait(claim="...")
    batch = client.verify_batch(claims=[...])
    results = client.verify_batch_and_wait(claims=[...])
    status = client.get_status(task_id)
    client.select(task_id, claims=["The earth is flat."])

    # Resource namespaces
    client.verifications.list()
    client.verifications.get(id) / delete(id)
    client.usage()

Naming: ``text`` is a document, ``claim`` is a claim. ``extract`` takes
``text``; ``assess``, ``verify``, batch items and ``select`` take ``claim`` /
``claims``. The older spellings (``text=`` on assess / verify / batch items,
``texts=`` on select) are accepted as aliases and are not going away.

Design decisions:

* Single persistent ``httpx.Client`` per ``Lenz`` instance for HTTP
  keep-alive (saves ~80ms TLS handshake per call on warm pool). Use as
  a context manager for clean shutdown, or call ``close()`` explicitly.
* Exponential backoff on transient errors (5xx, 429). 3 retry attempts
  by default. ``Retry-After`` honored on 429s.
* ``Idempotency-Key`` auto-generated per call for ``verify``,
  ``verify_and_wait``, ``verify_batch``, ``verify_batch_and_wait``,
  ``select``, ``assess`` and ``extract`` (random, reused
  across that call's own retries) so a network drop doesn't run the request
  twice. Customer can override with explicit ``idempotency_key=...`` or opt
  out with ``idempotency=False``. (2.x sent a key on ``verify_batch`` and
  ``verify_batch_and_wait`` only when you passed one.)
* ``X-Lenz-API-Version`` header pinned per SDK release (``API_VERSION``), so
  the server answers every release in the response shape it was built for.
* ``X-Request-ID`` is captured from every response onto the typed error
  for support escalation.
"""

from __future__ import annotations

import copy
import logging
import time
import uuid  # noqa: F401  (tests patch ``lenz_io.client.uuid.uuid4``)
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager  # noqa: F401  (importable from here before the core existed)
from dataclasses import dataclass  # noqa: F401  (likewise)
from datetime import datetime
from typing import Any, Final, Literal, TypedDict, TypeVar, overload  # noqa: F401  (likewise)
from urllib.parse import quote  # noqa: F401  (likewise)

import httpx
from typing_extensions import Self

# Every name below lived in this module before the shared core existed and
# stays importable from it (callers, the CLI and the tests import them here).
from ._core import (
    _CANCELLED_FAILURE as _CANCELLED_FAILURE,
    _HEADER_NAME as _HEADER_NAME,
    _HEADER_VALUE as _HEADER_VALUE,
    _NO_OPTIONS as _NO_OPTIONS,
    _RESERVED_HEADERS as _RESERVED_HEADERS,
    _TERMINAL_STATUSES as _TERMINAL_STATUSES,
    _VERSION_HEADER as _VERSION_HEADER,
    API_VERSION as API_VERSION,
    ASSESS_LIST_TIMEOUT as ASSESS_LIST_TIMEOUT,
    ASSESS_TIMEOUT as ASSESS_TIMEOUT,
    DEFAULT_BASE_URL as DEFAULT_BASE_URL,
    DEFAULT_MAX_RETRIES as DEFAULT_MAX_RETRIES,
    DEFAULT_TIMEOUT as DEFAULT_TIMEOUT,
    EXTRACT_TIMEOUT as EXTRACT_TIMEOUT,
    MAX_TIMEOUT_SECONDS as MAX_TIMEOUT_SECONDS,
    NOT_GIVEN as NOT_GIVEN,
    NOT_SENDABLE as NOT_SENDABLE,
    POLL_BACKOFF as POLL_BACKOFF,
    POLL_BACKOFF_CAP as POLL_BACKOFF_CAP,
    POLL_HINT_MAX as POLL_HINT_MAX,
    POLL_HINT_MIN as POLL_HINT_MIN,
    RETRY_BACKOFF as RETRY_BACKOFF,
    REVIEW_POLL_DEFAULT as REVIEW_POLL_DEFAULT,
    REVIEW_POLL_FLOOR as REVIEW_POLL_FLOOR,
    URL_TIMEOUT_FLOOR as URL_TIMEOUT_FLOOR,
    WAIT_TIMEOUT as WAIT_TIMEOUT,
    CitationPair as CitationPair,
    NotGiven as NotGiven,
    VerifyBatchItem as VerifyBatchItem,
    _aborts_on_long_stated_wait as _aborts_on_long_stated_wait,
    _after_response as _after_response,
    _after_transport_error as _after_transport_error,
    _already_deleted as _already_deleted,
    _assess_payload as _assess_payload,
    _batch_item_body as _batch_item_body,
    _batch_payload as _batch_payload,
    _batch_results as _batch_results,
    _blank_webhook_url as _blank_webhook_url,
    _body_error_code as _body_error_code,
    _borrowed_user_agent as _borrowed_user_agent,
    _call_key as _call_key,
    _call_options as _call_options,
    _CallOptions as _CallOptions,
    _carrying_key as _carrying_key,
    _check_assess_forms as _check_assess_forms,
    _check_failed as _check_failed,
    _check_headers as _check_headers,
    _check_job as _check_job,
    _check_legacy_aliases as _check_legacy_aliases,
    _check_page_size as _check_page_size,
    _check_payload as _check_payload,
    _check_retries as _check_retries,
    _check_served_version as _check_served_version,
    _check_started_by_conflict as _check_started_by_conflict,
    _check_timeout as _check_timeout,
    _check_user_agent as _check_user_agent,
    _citecheck_failed as _citecheck_failed,
    _citecheck_job as _citecheck_job,
    _citecheck_payload as _citecheck_payload,
    _citecheck_started_by_conflict as _citecheck_started_by_conflict,
    _client_settings as _client_settings,
    _ClientOptions as _ClientOptions,
    _continuation_failed as _continuation_failed,
    _continuation_status as _continuation_status,
    _continue_review_payload as _continue_review_payload,
    _continue_started_by_conflict as _continue_started_by_conflict,
    _copy_api_key as _copy_api_key,
    _default_headers as _default_headers,
    _exhausted as _exhausted,
    _extract_payload as _extract_payload,
    _extracted as _extracted,
    _failure_of as _failure_of,
    _first_page as _first_page,
    _given as _given,
    _is_cancel_body as _is_cancel_body,
    _is_check_body as _is_check_body,
    _is_citecheck_body as _is_citecheck_body,
    _is_continue_accepted_body as _is_continue_accepted_body,
    _is_full_review_body as _is_full_review_body,
    _job_key as _job_key,
    _json_or_none as _json_or_none,
    _key_header as _key_header,
    _list_certificates_params as _list_certificates_params,
    _list_checks_params as _list_checks_params,
    _list_reviews_params as _list_reviews_params,
    _merge_headers as _merge_headers,
    _names_the_continuation as _names_the_continuation,
    _names_the_job as _names_the_job,
    _no_key as _no_key,
    _not_sendable as _not_sendable,
    _one_input as _one_input,
    _optional_query_str as _optional_query_str,
    _page_size_kw as _page_size_kw,
    _poll_hint as _poll_hint,
    _poll_timeout as _core_poll_timeout,
    _prepare as _prepare,
    _read_batch_accepted as _read_batch_accepted,
    _read_status as _read_status,
    _request_settings as _request_settings,
    _resolve as _resolve,
    _results_context as _results_context,
    _retry_sleep as _retry_sleep,
    _review_continuation_job as _review_continuation_job,
    _review_failed as _review_failed,
    _review_job as _review_job,
    _review_params as _review_params,
    _review_payload as _review_payload,
    _review_started_by_conflict as _review_started_by_conflict,
    _seconds as _seconds,
    _segment as _segment,
    _select_texts as _select_texts,
    _snapshot as _snapshot,
    _stated_retry_after as _stated_retry_after,
    _status_path as _status_path,
    _unexpected_answer as _unexpected_answer,
    _unreadable_continuation_end as _unreadable_continuation_end,
    _user_agent as _user_agent,
    _verification_from_terminal as _verification_from_terminal,
    _verifications_params as _verifications_params,
    _verify_payload as _verify_payload,
    _wait_budget as _wait_budget,
    _wait_result as _wait_result,
    _wait_task_id as _wait_task_id,
    _walk as _walk,
    _well_formed as _well_formed,
    _with_options_layer as _with_options_layer,
)
from ._polling import JobPoll, TaskPoll, _progress_copy
from ._shared import (
    FileInput,
    ReviewEscalateInput,
    _parse_content_disposition_filename,
    _prepare_extract_file_multipart,
    _prepare_review_file_multipart,
)
from .errors import (
    MAX_RETRY_AFTER_SLEEP as MAX_RETRY_AFTER_SLEEP,
    NO_RETRY_429_CODES as NO_RETRY_429_CODES,
    UPSTREAM_503_CODES as UPSTREAM_503_CODES,
    CheckFailed as CheckFailed,
    CheckTimeout as CheckTimeout,
    CitecheckFailed as CitecheckFailed,
    CitecheckTimeout as CitecheckTimeout,
    LenzAPIError as LenzAPIError,
    LenzApiVersionError as LenzApiVersionError,
    LenzAuthError as LenzAuthError,
    LenzConnectionError as LenzConnectionError,
    LenzError as LenzError,
    LenzGoneError as LenzGoneError,
    LenzNeedsInputError as LenzNeedsInputError,
    LenzNotFoundError as LenzNotFoundError,
    LenzPipelineError as LenzPipelineError,
    LenzRateLimitError as LenzRateLimitError,
    LenzRequestTimeoutError as LenzRequestTimeoutError,
    LenzTimeoutError as LenzTimeoutError,
    LenzUsageError as LenzUsageError,
    ReviewFailed as ReviewFailed,
    ReviewTimeout as ReviewTimeout,
    map_response_to_error as map_response_to_error,
)
from .models import (
    AssessResponse as AssessResponse,
    BatchAccepted as BatchAccepted,
    BatchItemResult as BatchItemResult,
    CancelResult as CancelResult,
    Certificate as Certificate,
    CertificateListPage as CertificateListPage,
    CertificateSummary as CertificateSummary,
    Check as Check,
    CheckItemInput as CheckItemInput,
    CheckListPage as CheckListPage,
    CheckResult as CheckResult,
    CheckSummary as CheckSummary,
    Citecheck as Citecheck,
    CitecheckStarted as CitecheckStarted,
    ClaimLocation as ClaimLocation,
    ExtractedClaims as ExtractedClaims,
    ExtractedStatement as ExtractedStatement,
    FailureBlock as FailureBlock,
    Finding as Finding,
    FindingTriage as FindingTriage,
    Progress as Progress,
    Result as Result,
    ReviewContinueAccepted as ReviewContinueAccepted,
    ReviewExport as ReviewExport,
    ReviewExportFormat as ReviewExportFormat,
    ReviewFull as ReviewFull,
    ReviewIssues as ReviewIssues,
    ReviewList as ReviewList,
    ReviewListItem as ReviewListItem,
    ReviewMoreCitation as ReviewMoreCitation,
    ReviewStarted as ReviewStarted,
    Source as Source,
    SuggestedEdit as SuggestedEdit,
    SuggestedEdits as SuggestedEdits,
    SuppliedSource as SuppliedSource,
    TaskAccepted as TaskAccepted,
    TaskAcceptedResult as TaskAcceptedResult,
    TaskStatus as TaskStatus,
    UncheckedItem as UncheckedItem,
    Usage as Usage,
    Verification as Verification,
    VerificationList as VerificationList,
    VerificationListItem as VerificationListItem,
    VerificationResult as VerificationResult,
    VerifierKind as VerifierKind,
    _Body,
    _mark_replayed,
)

logger = logging.getLogger("lenz_io")

#: ``Lenz`` or a subclass, for ``with_options``' return type.
_Client = TypeVar("_Client", bound="Lenz")

#: An async job the poll loop waits on: a review, a citation check, or a check.
_Job = TypeVar("_Job", ReviewFull, Citecheck, Check)


class _VerificationsNamespace:
    """``client.verifications.{list,get,delete}``."""

    def __init__(self, parent: Lenz) -> None:
        self._p = parent

    def list(
        self,
        *,
        page: int = 1,
        page_size: int | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> VerificationList:
        """One page of your verifications, newest first.

        ``page_size`` (optional): items per page, a whole number from 1 to 100
        (``ValueError`` otherwise, before any request). Omitted, the server's
        default (20) applies. The page size served is echoed as
        ``page_size`` on the result. Since 3.2.

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
        """
        options = _call_options(timeout, max_retries, extra_headers, "verifications.list()")
        params = _verifications_params(page, _check_page_size(page_size))
        body = self._p._request("GET", "/verifications", params=params, options=options)
        return VerificationList.model_validate(body, context=self._p._results)

    def iter(
        self,
        *,
        page: int = 1,
        page_size: int | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> Iterator[VerificationListItem]:
        """Every verification on your account, newest first, page after page
        from ``page`` (default 1).

        Fetches a page only when the items before it have been consumed, reads
        the page size from each response, and stops after a short or empty
        page, once the pages read reach the response's ``total``, or when the
        server answers another page than the one asked for. ``page`` must be
        1 or more (``ValueError``). ``page_size`` (1 to 100, ``ValueError``
        otherwise, since 3.2) is sent on every page request; omitted, the
        server's default (20) applies::

            for item in client.verifications.iter(page_size=100):
                print(item.verification_id, item.verdict)

        Since 3.0. ``list(page=...)`` reads one page.

        Request options (``timeout``, ``max_retries``, ``extra_headers``)
        apply to every page request, and a bad one raises here, before the
        first page: see :meth:`Lenz.with_options`.
        """
        # Checked and snapshotted now: every page is read with these.
        options = _call_options(timeout, max_retries, extra_headers, "verifications.iter()")
        _check_page_size(page_size)
        return _walk(lambda n: self.list(page=n, **_page_size_kw(page_size), **_given(options)), _first_page(page))

    def get(
        self,
        verification_id: str,
        *,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> VerificationResult:
        """Fetch a single verification by id.

        Works without an API key — the server accepts optional Bearer:
        anon callers see any public + non-hidden claim, authed callers
        additionally see their own at any visibility / status.

        With a key, also accepts the ``task_id`` that ``verify`` returned: a
        completed run returns its verification. A run with no result yet
        raises :class:`LenzVerificationNotReadyError` while it is running or
        waiting for input, and :class:`LenzPipelineError` when it failed. To
        wait for a run, use ``client.wait(task_id)``.

        Raises :class:`LenzGoneError` (HTTP 410) when the account's retention period has removed the verification.

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
        """
        options = _call_options(timeout, max_retries, extra_headers, "verifications.get()")
        vid = _segment(verification_id, "verifications.get() needs a verification_id.", "verification_id")
        body = self._p._request(
            "GET",
            f"/verifications/{vid}",
            auth_required=False,
            auth_optional=True,  # send the key if we have one → owner sees private rows
            options=options,
        )
        return VerificationResult.model_validate(body, context=self._p._results)

    def get_certificate(
        self,
        verification_id: str,
        *,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> Certificate:
        """Download the warranty certificate for a covered verification.

        Resolved by (verification, ACCOUNT), not by verification alone: one
        cached analysis can have several holders, each with their own
        certificate and their own cap, so this returns YOUR certificate over
        this analysis and never another customer's.

        Raises :class:`LenzNotFoundError` (a ``LenzError``, status 404) when
        this verification carries no certificate for your account — which is also what an uncovered verdict
        returns, so check ``verification.coverage.status`` first rather than
        using a 404 here to mean "not covered".

        The document is byte-identical to the public
        ``/certificate/<certificate_id>.json``, so it verifies with the
        published open-source checker without involving Lenz. A withdrawn
        certificate is still served — it is the record of what was warranted.

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
        """
        options = _call_options(timeout, max_retries, extra_headers, "verifications.get_certificate()")
        vid = _segment(verification_id, "verifications.get_certificate() needs a verification_id.", "verification_id")
        body = self._p._request("GET", f"/verifications/{vid}/certificate", options=options)
        return Certificate.model_validate(body, context=self._p._results)

    def delete(
        self,
        verification_id: str,
        *,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> bool:
        """Idempotent. Retry-on-404 returns True ("already deleted").

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
        """
        options = _call_options(timeout, max_retries, extra_headers, "verifications.delete()")
        vid = _segment(verification_id, "verifications.delete() needs a verification_id.", "verification_id")
        # Idempotent DELETE: a 404 (the row already gone, e.g. the reply to an
        # earlier delete was lost) is a success (``_already_deleted``).
        self._p._recovering(_already_deleted, "DELETE", f"/verifications/{vid}", options=options)
        return True


class Lenz:
    """Top-level client.

    The constructor accepts ``api_key=None``. Auth-required methods on an un-keyed client raise
    ``LenzMissingKeyError`` (a ``LenzAuthError``, since 3.2) with a link to
    ``/api-credentials``, before sending.

    Reads ``LENZ_API_KEY`` from the environment if no key is passed. An
    empty or whitespace-only ``api_key`` is no key and never reads the
    environment (auth-required methods raise ``LenzMissingKeyError``). ASCII
    whitespace around a key (a trailing newline from a file or an
    environment variable, say) is dropped silently, with no warning (since
    3.2); what is left must be printable ASCII without spaces (a space, a
    tab, a line break, another control character or a non-ASCII character
    inside it raises ``LenzInvalidKeyError``, a ``LenzAuthError``, here,
    since 3.2).

    ``timeout`` with ``http_client=``: since 3.2 a ``timeout`` you pass
    (``30.0`` included) is sent on each request (the client you passed is not
    changed); left out, that client's own timeout applies. Left out on a
    client the SDK creates, it is 30 s (``DEFAULT_TIMEOUT``).

    ``user_agent`` replaces the SDK's User-Agent, also on requests sent
    through a client given as ``http_client=`` (set on each request; the
    client's own headers are not changed). Without it, such a client sends
    the SDK's User-Agent unless it set its own.

    .. deprecated:: 3.3
       ``legacy_aliases`` and the deprecated 2.x fields it fills in (including
       the ``"Error"`` verdict of a failed ``assess`` row) will be removed in a
       future major release (4.0). Read a failed row from ``status == "failed"``
       and its ``failure`` block (``code``, ``retryable``). No warning is
       raised and nothing changes now.

    ``legacy_aliases`` (default ``True``, since 3.2): ``True`` fills in every
    deprecated 2.x field from the current response shape, as 3.0 and 3.1 did.
    ``False`` reads each result exactly as the API sent it in the
    ``2026-10-11`` shape: no deprecated field is computed (each holds what
    the server sent, else its empty default; the numeric ``Usage`` aliases
    hold ``None``), a failed ``assess`` row keeps ``verdict`` and
    ``confidence`` ``None``, ``extract``'s ``status`` reads
    ``no_checkable_claim`` and a ``cancelled`` status with no failure block
    has ``failure`` ``None``. Errors keep their classes and fields, except
    that an error's ``code`` is exactly the ``code`` of the response body
    (since 3.2); webhook parsing is unchanged. The README lists every field
    it changes.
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
        legacy_aliases: bool = True,
    ) -> None:
        given_timeout = timeout
        self._api_key, self._base_url, timeout, max_retries = _client_settings(
            api_key, base_url, timeout, max_retries, "Lenz()"
        )
        self._legacy_aliases = _check_legacy_aliases(legacy_aliases, "Lenz()")
        self._results = _results_context(self._legacy_aliases)
        self._timeout = timeout
        self._max_retries = max_retries
        self._owns_client = http_client is None
        # A client given ``http_client=`` has its own default headers: the
        # User-Agent goes on each request instead (``_borrowed_user_agent``).
        self._borrowed = http_client is not None
        # A ``timeout=`` given with a borrowed ``http_client=`` is sent on each
        # request (the borrowed client is not changed); left out, the borrowed
        # client's own timeout applies.
        self._send_timeout = self._borrowed and not isinstance(given_timeout, NotGiven)
        user_agent = _check_user_agent(user_agent, "Lenz()")
        self._user_agent = user_agent or None
        self._sdk_user_agent = user_agent or _user_agent()
        self._options = _ClientOptions()
        # ``user_agent`` lets a wrapper (e.g. the CLI) override just the UA while
        # the SDK keeps ownership of every other default header — so a new
        # default header can't be silently dropped by a hand-copied client.
        self._client = http_client or httpx.Client(
            timeout=httpx.Timeout(timeout), headers=_default_headers(self._sdk_user_agent)
        )

        # Resource namespaces (Stripe pattern for CRUD on past verifications)
        self.verifications = _VerificationsNamespace(self)

    # ── lifecycle ──

    def close(self) -> None:
        """Close the connection pool, if this client created it. A client
        given ``http_client=`` leaves it open (it is yours), and a copy made
        by :meth:`with_options` never closes the pool it shares: close the
        client you made the copies from."""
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
        """A copy of this client with other request options, sharing its
        connection pool, key and base URL. Cheap: make one per request if you
        like. The client it was made from is not changed::

            fast = client.with_options(timeout=10, max_retries=0)
            fast.usage()

            traced = client.with_options(extra_headers={"X-Trace-Id": trace_id})
            traced.assess(claim="...")

        Every method also takes the same three options as keywords, for one
        call: ``client.assess(claim="...", timeout=20)``.

        * ``timeout``: one HTTP attempt, in seconds (a number greater than 0)
          or an ``httpx.Timeout``. httpx applies it per phase (connect, read,
          write, pool) and the read limit to each chunk, so it is an
          inactivity limit, not a bound on the whole call, and retries each get
          their own. Here ``None`` means no timeout, as on ``Lenz(timeout=None)``;
          on a single call ``timeout=None`` keeps the client's (pass
          ``httpx.Timeout(None)`` for no timeout on one call). ``extract`` and
          ``assess`` take at least 150 s / 100 s when the timeout is the
          client's own; a timeout set on a copy (since 3.2) or passed to the
          call is used as given, even below that. A shorter one can end a
          call the server is still running, and charging for: retry it with
          the same ``idempotency_key`` to get its answer rather than a
          second charge.
        * ``max_retries``: how often a request that failed in a way worth
          retrying (a 5xx, a 429, a dropped connection) is sent again: a whole
          number, 0 or more.
        * ``extra_headers``: headers added to every request, merged over the
          copy's own by name, case-insensitively. ``None`` as a value removes a
          header a copy added. The SDK's own headers (``X-Lenz-API-Version``,
          ``Idempotency-Key``, ``Authorization``, ``Content-Type``,
          ``Content-Length``, ``Host``, ``Transfer-Encoding``) are refused.
        * ``api_key`` (since 3.2): the copy's own key, for example one user's
          OAuth access token (``lat_...``) on a server acting for several
          users, sharing the pool. ASCII whitespace around the key is
          dropped silently; a key with a space, a control or a non-ASCII
          character inside it raises ``LenzInvalidKeyError`` (a
          ``LenzAuthError``) here (since 3.2). An empty or whitespace-only key, or ``None``, gives a copy
          with no key (a call that needs one raises ``LenzMissingKeyError`` before
          sending). A copy never reads ``LENZ_API_KEY``. Left out, the copy
          keeps the key it was made from.

        A copy reads results with the client's ``legacy_aliases`` (set on the
        constructor only).

        Per option, a call's keyword wins over the copy, and the copy over the
        client. A bad value raises ``LenzUsageError`` (a ``ValueError``, with
        ``code`` ``invalid_option`` or ``invalid_header``) here, before any
        request.
        The wait helpers keep their own ``timeout`` (how long to wait); the
        timeout of each of their requests comes from the copy or the client.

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
        clone.verifications = _VerificationsNamespace(clone)
        return clone

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    # ── marquee verbs (top-level shortcuts) ──

    def verify(
        self,
        claim: str = "",
        *,
        text: str = "",
        language: str = "",
        visibility: str = "",
        depth: str = "",
        idempotency: bool = True,
        idempotency_key: str | None = None,
        source_url: str = "",
        webhook_url: str = "",
        supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> TaskAcceptedResult:
        """Submit a claim for verification. Returns a ``task_id``; the
        pipeline runs async. For sync ergonomics use ``verify_and_wait``.

        ``claim``: the statement to check. ``text=`` is accepted as an alias
        (``claim`` wins if both are given).

        ``language`` (optional): output language for the verification's
        prose fields. See module docstring for supported codes. ``'auto'``
        answers in the language of the submitted text; a concrete code always
        wins.

        ``visibility`` (optional): ``'private'`` (default, owner-only) or
        ``'unlisted'`` (readable by verification_id / at the /c/ URL, but
        never surfaced in the Library or search). Omit for private.

        ``depth`` (optional): ``'standard'`` (default) or ``'low'`` (shallower
        check — fewer sources, faster). Both cost 1 check (0 on a cache hit on
        your account). The completed ``Verification.depth`` echoes the depth the
        verdict was actually produced with, which can be ``'standard'`` for a
        ``'low'`` request served from cache.

        ``idempotency`` (default ``True``): send an ``Idempotency-Key`` so a
        retry after a network drop returns the task the first attempt started
        instead of starting — and paying for — a second one. The key is random
        per call and reused across this SDK's own retries; pin your own with
        ``idempotency_key=`` to make a retry from a different process replay
        too, or pass ``idempotency=False`` to send none. Never derived from
        the claim: the same claim sent again later is a new verification.

        A blank claim raises ``ValueError`` before sending (since 3.2).

        ``source_url`` (optional): where the claim was found, kept with the
        verification; sent only when not empty (since 3.2). ``webhook_url`` (optional): where to send this
        verification's ``verification.*`` events; leave it out (or blank) for
        your key's default webhook URL.

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
        """
        _call_options(timeout, max_retries, extra_headers, "verify()")
        return self._verify_submit(
            claim=claim,
            text=text,
            source_url=source_url,
            webhook_url=webhook_url,
            language=language,
            visibility=visibility,
            depth=depth,
            supplied_sources=supplied_sources,
            idempotency_key=_call_key(idempotency_key, idempotency),
            timeout=timeout,
            max_retries=max_retries,
            extra_headers=extra_headers,
        )

    def verify_batch(
        self,
        *,
        claims: Sequence[VerifyBatchItem | dict[str, Any]],
        webhook_url: str = "",
        language: str = "",
        visibility: str = "",
        depth: str = "",
        supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
        idempotency_key: str | None = None,
        idempotency: bool = True,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> BatchAccepted:
        """Submit multiple claims in one call. Returns a ``batch_id`` and
        per-claim ``task_id``s. Each item has its own lifecycle and webhook.

        ``language`` (optional): batch-wide output-language default. Each
        item dict may set its own ``language`` key to override the
        batch-wide value — server is authoritative on the merge.

        ``visibility`` (optional): batch-wide default, ``'private'`` or
        ``'unlisted'``. Each item dict may set its own ``visibility`` key
        to override the batch-wide value.

        ``depth`` (optional): batch-wide default, ``'standard'`` or ``'low'``
        (shallower check — fewer sources, faster; both cost 1 check per claim).
        Each item dict may set its own ``depth`` key to override the
        batch-wide value.

        ``idempotency`` (default ``True``): send an ``Idempotency-Key`` for
        the whole batch, so a retry after a network drop returns the tasks the
        first attempt started instead of starting, and paying for, them again.
        The key is random per call and reused across this SDK's own retries;
        pin your own with ``idempotency_key=`` (it wins), or pass
        ``idempotency=False`` to send none. (Since 3.0; 2.x sent a key only
        when you passed one.)

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
        """
        _call_options(timeout, max_retries, extra_headers, "verify_batch()")
        return self._verify_batch(
            claims=claims,
            webhook_url=webhook_url,
            language=language,
            visibility=visibility,
            depth=depth,
            supplied_sources=supplied_sources,
            idempotency_key=_call_key(idempotency_key, idempotency),
            timeout=timeout,
            max_retries=max_retries,
            extra_headers=extra_headers,
        )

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
        """Pull the verifiable factual statements out of any text. Sync; 1 check
        per call that returns at least one statement when not served from cache
        (0 when none are found or cached), and capped at 1000 calls/account/day
        (shared across your API keys).

        ``context`` (optional, 1 to 1,500 characters after trimming): brief
        surrounding text for disambiguation only (resolving pronouns, omitted
        subjects, or scope in a selected excerpt; claims are never extracted
        from it). Not supported when ``text`` is a URL or on :meth:`extract_file`.

        ``language`` (optional): return extracted statements in the target
        language. Status enums stay English. Leave it out for
        English. ``"auto"`` writes the statements in the language of ``text``
        (for a ``text`` that is a single URL, of the fetched page); a short
        or undetectable text, or a detector failure, gives English. A
        concrete code always wins. The result's ``language`` says which one
        the statements are written in: pass it on to ``check``, ``assess`` or
        ``verify`` as ``language`` to keep a chain in one language.

        ``focus`` (optional): narrow the result to the claims it describes,
        e.g. ``"market size, growth and competitors"``. At most 300
        characters — a longer focus is rejected with a 422, never truncated.

        A focus can only SELECT from the claims the extractor found: it
        cannot add a claim, reword one, reorder them, change the output
        language, or change what counts as a claim. A claim you get back is
        one an unfocused call would have returned too, verbatim.

        When the text has claims but none fall within the focus, ``status``
        is ``"no_match"`` and ``claims`` is empty — the unfocused
        list is never substituted. Widen the focus and call again. A focused
        call costs the same single unit of the daily cap.

        ``locate`` (optional): with ``True``, only the claims that could be
        traced directly back to the text are returned, and each claim's
        ``positions`` says where the text makes it (``start``/``end`` index the
        ``text`` you sent, in code points, so ``text[start:end]`` is the
        passage). A claim found nowhere in the text, or found with a
        different figure, is left out; if that leaves no claim, ``status``
        is ``"not_a_claim"``. Locating adds a few seconds. If the claims
        cannot be located, ``positions`` is ``None`` and the list is returned
        unfiltered. Leave it ``None`` to use the server default (currently
        off); an explicit ``False`` is sent as such.

        ``timeout`` (optional): per-call HTTP timeout in seconds (or an
        ``httpx.Timeout``), overriding the client default for this one
        request, used as given, and so is a copy's (``with_options``, since
        3.2). Otherwise ``extract`` uses ``EXTRACT_TIMEOUT`` (150s), or your
        client timeout when you configured a longer one: a long input can
        take more than a minute to extract.
        ``max_retries`` and ``extra_headers``: see :meth:`Lenz.with_options`.

        ``idempotency`` (default ``True``): send an ``Idempotency-Key`` so the
        SDK's own retry after a timeout or network drop replays the first
        answer instead of running the extraction — and using a unit of the
        daily cap — again. The key is random per call and reused across its
        retries; pin your own with ``idempotency_key=``, or pass
        ``idempotency=False`` to send none. Never derived from the text.

        When ``text`` is one URL (web page, Google Doc, direct PDF, image, or audio URL)
        and the resource behind it cannot be read, the call raises :class:`LenzValidationError` (HTTP 422)
        with ``code`` ``"page_unreadable"`` and ``fix`` ``"Paste the page's text instead."``;
        it is not retried. Work that failed on our side is a 502 with ``code`` ``"internal"``.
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
        """Pull verifiable factual statements directly out of a Word (.docx),
        PDF (.pdf), image (.png, .jpg, .webp), or audio (.mp3, .m4a, .wav,
        .ogg, .webm) file. Sync; 1 check per call that returns at least one
        statement when not served from cache (0 when none are found or
        cached), and capped at 1000 calls/account/day (shared across your
        API keys).

        ``file``: a path (:class:`pathlib.Path` or ``str``), raw ``bytes``,
        or a binary file-like stream (such as an open file or :class:`io.BytesIO`).
        When passing bytes or a stream without a ``.name`` attribute, supply
        ``filename=``.

        ``filename`` (optional): explicit filename used for MIME type detection
        and multipart upload metadata. Required when passing raw ``bytes`` or
        anonymous streams.

        ``content_type`` (optional): override the MIME type sent in the multipart
        payload. Inferred from ``filename`` or the file path when omitted.

        ``language`` (optional): return extracted claims in the target
        language. Defaults to the document's own language (unlike :meth:`extract`
        which defaults to English). Leave it empty or pass ``"auto"`` for the
        document's language. A concrete language code always wins.

        ``focus`` (optional): narrow the result to the claims it describes,
        e.g. ``"market size, growth and competitors"``. At most 300
        characters — a longer focus is rejected with a 422, never truncated.

        ``locate`` (optional): with ``True``, only the claims that could be
        traced directly back to the document are returned, and each claim's
        ``positions`` carries the matched passage in ``text`` (``start`` and
        ``end`` are ``None``, as with URL extraction). Leave ``None`` for
        server default.

        ``start_page`` / ``end_page`` (optional, PDF only): 1-indexed inclusive
        page bounds (1 to 300, ``start_page <= end_page``) restricting claim
        extraction to a specific page range of a PDF. Opening prose from the
        start of the PDF is retained as background context when ``start_page > 1``.
        Passing either parameter for a non-PDF file raises :class:`LenzUsageError`.

        ``timeout`` (optional): per-call HTTP timeout in seconds (or an
        ``httpx.Timeout``), overriding the client default for this one
        request. Uses ``EXTRACT_TIMEOUT`` (150s) floor by default.

        ``idempotency`` (default ``True``): send an ``Idempotency-Key`` so the
        SDK's retry after a timeout or network drop replays the first
        answer instead of running the extraction again.

        ``max_retries`` and ``extra_headers``: see :meth:`Lenz.with_options`.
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

    def assess(
        self,
        claim: str = "",
        *,
        text: str = "",
        claims: list[str] | None = None,
        language: str = "",
        suggest_rewrite: bool = False,
        timeout: float | httpx.Timeout | None = None,
        idempotency: bool = True,
        idempotency_key: str | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> AssessResponse:
        """Fast verdict via a multi-model panel (legacy endpoint; prefer
        :meth:`check` with ``verifier="fact"``). Sync, typically ~15s.

        Two input forms, one response shape:

        * ``claim``: one statement to check. If it contains several claims,
          each is verdicted separately (up to 20). ``text=`` is accepted as an
          alias (``claim`` wins if both are given).
        * ``claims``: a list of up to 20 statements, assessed in one call
          (one parallel wave, ~15s). Exactly one ``AssessClaim`` comes
          back per item, in the order sent::

              out = client.extract(text=llm_output)
              claims = [s.statement for s in out.statements]
              quick = [row for i in range(0, len(claims), 20)  # 20 a call
                       for row in client.assess(claims=claims[i : i + 20]).claims]

          The two forms are mutually exclusive — passing ``claims`` together
          with a non-empty ``claim`` / ``text`` raises ``ValueError``. So do
          (since 3.2, before sending) a blank ``claim``, an empty ``claims``
          list and a blank item in it.

        Each ``AssessClaim`` has a ``verdict`` ("True" / "Mostly True" /
        "Mixed" / "Mostly False" / "False", "No Public Record" when the
        reviewers found no public record that would show the claim, or
        "Error"), a categorical
        ``confidence`` ("high" / "medium" / "low"), and an optional
        ``verification_url`` pointing at the deep ``Verification`` when
        /assess found a matching stored claim.

        A row with ``status == "failed"`` could not be given a verdict (its
        ``verdict`` reads ``"Error"``). It stays in position, is not charged,
        and says why: ``failure.code`` is ``no_checkable_claim`` /
        ``upstream_unavailable`` / ``internal`` (an open set; resend a row
        when ``failure.retryable`` is true), ``failure.detail`` names the
        cause, and ``failure.hint`` is one sentence on what to send next. A
        compound list item is assessed on its main claim; the other claims
        found in it are listed on that row in ``more_claims`` — send them as
        their own items to check the rest. (The deprecated ``error_code``
        carries the same code as ``failure.code``; ``hint`` and
        ``identified_claims`` keep their original meaning.)

        A "No Public Record" row is a completed assessment: it has a
        ``confidence`` of ``"medium"`` or ``"low"`` (never ``"high"``), no
        score and no ``suggested_rewrite``. An assessment whose reviewers did
        not reach an answer is a failed row instead: not charged,
        ``upstream_unavailable`` and retryable.

        Use ``confidence`` to decide when to escalate: ``"low"`` rows are
        worth re-running through ``verify_batch_and_wait`` for the full
        multi-model verification pipeline with sources.

        ``language`` (optional, default ``""``): set to any of the 39 supported
        codes (e.g. ``'es' / 'de' / 'fr' / 'it' / 'pt' / 'nl'``) to receive
        the claim text in that language, or to ``'auto'`` to answer in the
        language of the submitted text (with a ``claims`` list, one language is
        chosen for the whole request: the one most items are written in, else
        English; name a code for a mixed-language list). Verdict enums always
        English.
        Empty string omits the field from the request body — preserves
        byte-identical behavior for existing English callers.

        ``suggest_rewrite=True`` also writes ``suggested_rewrite`` on each
        row: the claim with its wrong part corrected, for a claim the check
        found ``"False"`` or ``"Mostly False"`` with high confidence (``None``
        otherwise, or when there is no correction to write). Both forms, per
        row, at no extra check. It is written from the assessment's reasoning
        and is not itself verified: review it, or run it through ``verify``,
        before using it. ``False`` sends nothing.

        ``timeout`` (optional): per-call HTTP timeout in seconds (or an
        ``httpx.Timeout``), overriding the client default for this one
        request, used as given, and so is a copy's (``with_options``, since
        3.2). Both forms otherwise use ``ASSESS_TIMEOUT`` (100s), or your
        client timeout when you configured a longer one — the server runs framing and a multi-model panel inside one
        request, and a long text can use the server's whole 90s budget.
        ``max_retries`` and ``extra_headers``: see :meth:`Lenz.with_options`.

        ``idempotency`` (default ``True``): send an ``Idempotency-Key`` so a
        retry after a network drop replays the first response instead of
        running — and paying for — the call twice. The key is random per
        invocation and reused across this SDK's own retries; pin your own with
        ``idempotency_key=`` to make a retry from a different process replay
        too, or pass ``idempotency=False`` to send none.

        Deliberately NOT derived from the claim text: an identical claim sent
        an hour later is a NEW question, and a content-derived key would
        replay the first answer for 24h — including for a claim whose verdict
        the server would otherwise refresh.

        Paid — see ``client.usage()``. 1 check per claim assessed (0 on a
        cache hit on your account); a single-string input read as N claims
        (up to 20) costs N; ``Error`` rows cost 0.
        """
        _call_options(timeout, max_retries, extra_headers, "assess()")
        _check_assess_forms(claim, text, claims)
        key = _call_key(idempotency_key, idempotency)
        if claims is not None:
            return self._assess(
                claims=claims,
                language=language,
                suggest_rewrite=suggest_rewrite,
                timeout=timeout,
                idempotency_key=key,
                max_retries=max_retries,
                extra_headers=extra_headers,
            )
        return self._assess(
            text=_one_input(claim, text),
            language=language,
            suggest_rewrite=suggest_rewrite,
            timeout=timeout,
            idempotency_key=key,
            max_retries=max_retries,
            extra_headers=extra_headers,
        )

    def select(
        self,
        task_id: str,
        *,
        claims: list[str] | None = None,
        texts: list[str] | None = None,
        idempotency: bool = True,
        idempotency_key: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> BatchAccepted:
        """Resolve a needs-input interrupt by selecting one or more claims.

        Pass ``claims=`` — the exact wording of the claim(s) you're choosing
        (entries from the prior status's ``claims``). Each
        selected claim fans out into its own pipeline; the returned
        ``BatchAccepted`` carries one ``items`` entry (each with its own
        ``task_id``) per claim. Poll each via ``get_status`` / ``wait``.
        ``texts=`` is accepted as an alias. Given both, the one the API would
        read is sent: ``texts`` when it has a non-blank item, else ``claims``.

        Selection is by text, not index. Every claim must match one that was
        offered in the prior interrupt — the server rejects anything else with
        a 422. To resolve a single claim, pass a one-element list. Blank items
        are sent (the API drops them); an empty list, or one with every item
        blank, raises ``LenzUsageError`` (``empty_list``) before sending, with
        the API's sentence.

        ``idempotency`` (default ``True``): send an ``Idempotency-Key`` so a
        retry after a network drop returns the tasks the first attempt started
        instead of starting a second set. Random per call and reused across
        this SDK's own retries; pin your own with ``idempotency_key=``, or pass
        ``idempotency=False`` to send none.

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
        """
        _call_options(timeout, max_retries, extra_headers, "select()")
        chosen = _select_texts(claims, texts)
        return self._select(
            task_id,
            texts=chosen,
            idempotency_key=_call_key(idempotency_key, idempotency),
            timeout=timeout,
            max_retries=max_retries,
            extra_headers=extra_headers,
        )

    def get_status(
        self,
        task_id: str,
        *,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> TaskStatus:
        """Poll the pipeline status. Use ``verify_and_wait`` for sync ergonomics.

        Raises :class:`LenzGoneError` (HTTP 410) when the task completed and the
        account's retention period has since removed its verification; a task
        that is still running never answers 410. Raises
        :class:`LenzInvalidResponseError` for a ``completed`` status with no
        ``result`` (the API never sends one), since 3.2.

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
        """
        return self._get_status(task_id, timeout=timeout, max_retries=max_retries, extra_headers=extra_headers)

    def cancel(
        self,
        task_id: str,
        *,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> CancelResult:
        """Stop a verification that has not finished (``POST /verify/{task_id}/cancel``).

        A cancelled run is not charged and saves nothing; work already under
        way (a model call in flight) is not billed to you, and the run stops
        at its next step. A run waiting for ``select`` is cancelled too.

        The call is safe to repeat and answers 200 whatever the state of the
        run, so losing a race is not an error. Read the result:

        - ``cancelled`` is ``True`` and ``status`` is ``"cancelled"``: the run
          is cancelled, by this call or an earlier one, so a repeated or
          retried cancel answers ``True`` too.
        - ``cancelled`` is ``False``: the run is not cancelled, and ``status``
          is its status, normally ``"completed"`` (the verification exists and
          was charged as usual) or ``"failed"``. A task that ``select``
          already resolved answers ``False`` with ``"needs_input"``: cancel
          the task ids ``select`` returned.

        ``client.wait(task_id)`` and ``get_status`` then see ``cancelled``;
        ``wait`` raises :class:`LenzPipelineError` with
        ``failure_class == "cancelled"``.

        Raises :class:`LenzNotFoundError` (404) for an unknown task, another
        account's, or a task started on the website. A task that is a
        review's verification raises :class:`LenzError` with
        ``code == "use_review_cancel"`` (409): cancel the review with
        :meth:`cancel_review`, which stops everything in it. A server error or
        a dropped connection is retried, as for every call that is safe to
        send twice.

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.

        Since 3.0.
        """
        options = _call_options(timeout, max_retries, extra_headers, "cancel()")
        tid = _segment(task_id, "cancel() needs a task_id.", "task_id")
        path = f"/verify/{tid}/cancel"
        body = self._request("POST", path, options=options)
        if not _is_cancel_body(body, task_id):
            raise _unexpected_answer("POST", path, body)
        return CancelResult.model_validate(body, context=self._results)

    # ── headline ergonomic ──

    def verify_and_wait(
        self,
        claim: str = "",
        *,
        text: str = "",
        source_url: str = "",
        webhook_url: str = "",
        language: str = "",
        visibility: str = "",
        depth: str = "",
        supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
        timeout: float = WAIT_TIMEOUT,
        idempotency: bool = True,
        idempotency_key: str | None = None,
        on_progress: Callable[[str, Progress], None] | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> Verification:
        """Submit + poll until the pipeline terminates.

        Returns the completed ``Verification`` on success. Raises:
          * ``LenzNeedsInputError`` if the pipeline pauses (multi_claim).
            Resolve via
            ``client.select(task_id, ...)`` then re-call this helper on
            the new task.
          * ``LenzPipelineError`` on terminal failure.
          * ``LenzTimeoutError`` if ``timeout`` elapses; the task may
            still finish server-side — recover via
            ``client.get_status(task_id)``.

        ``idempotency=True`` (default) auto-generates a key per call so a
        network drop after submit doesn't spawn a duplicate verification
        on retry. Customer can pin via ``idempotency_key="..."``.

        ``on_progress(task_id, progress)`` fires once per poll while the run
        is still going — the only way to see the stage during the ~90s wait,
        since this helper does the polling for you::

            client.verify_and_wait(
                claim="...",
                on_progress=lambda tid, p: print(f"{p.step} {p.index}/{p.total}"),
            )

        Equivalent to ``wait(verify(claim, ...))``, with the same
        idempotency-key handling (auto-generate / pin / disable).

        ``timeout`` defaults to ``WAIT_TIMEOUT`` (300s). The clock starts
        once the submit is accepted.

        ``max_retries``: the submit's retries (each poll is one request and a
        failed poll is read again on the next round). ``extra_headers``: added
        to the submit and to every poll. See :meth:`Lenz.with_options`; the
        timeout of each request comes from the copy or the client, since
        ``timeout`` here is how long to wait.
        """
        timeout = _wait_budget(timeout, WAIT_TIMEOUT, "verify_and_wait()")
        # Checked and snapshotted once: the submit and every poll use these.
        options = _call_options(None, max_retries, extra_headers, "verify_and_wait()")
        key = _call_key(idempotency_key, idempotency)
        with _carrying_key(key):
            accepted = self._verify_submit(
                claim=claim,
                text=text,
                source_url=source_url,
                webhook_url=webhook_url,
                language=language,
                visibility=visibility,
                depth=depth,
                supplied_sources=supplied_sources,
                idempotency_key=key,
                max_retries=options.max_retries,
                extra_headers=dict(options.headers),
            )
            logger.info("Submitted task: %s", accepted.task_id)
            # Only the headers reach the polls, and only when there are some, so
            # a subclass overriding ``wait`` with the 2.21 signature is still
            # called the way 2.21 called it.
            result = self.wait(
                accepted, timeout=timeout, on_progress=on_progress, **_given(_CallOptions(headers=options.headers))
            )
            if accepted.idempotent_replayed:
                _mark_replayed(result)
            return result

    def wait(
        self,
        task: str | TaskAccepted,
        *,
        timeout: float = WAIT_TIMEOUT,
        on_progress: Callable[[str, Progress], None] | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> Verification:
        """Block until an already-submitted task terminates, then return its
        ``Verification``.

        ``task`` is a ``task_id`` string OR the ``TaskAccepted`` returned by
        ``verify`` / ``select`` — so ``client.wait(client.verify(claim=...))``
        reads naturally. Raises ``ValueError`` for an empty id,
        ``LenzNeedsInputError`` / ``LenzPipelineError`` on terminal
        non-success (a verification cancelled elsewhere, such as the
        website's Stop button, raises the same ``LenzPipelineError`` as a
        failed one, with ``failure_class == "cancelled"``),
        ``LenzGoneError`` if its account's retention period has
        removed the verification, and ``LenzTimeoutError`` if ``timeout``
        (default ``WAIT_TIMEOUT``, 300s) elapses (the task may still finish
        server-side — resume via ``get_status``).

        A poll answered 401 / 403 (``LenzAuthError``) or 404
        (``LenzNotFoundError``) ends the wait at once with that error: no
        later poll would answer otherwise. A 5xx, a 429 or a network failure
        is polled again on the next round. (Since 3.0; 2.x polled through
        every error until the timeout.)

        ``extra_headers``: added to every poll (see :meth:`Lenz.with_options`).
        Each poll is one request, so there is no ``max_retries`` here; its
        timeout comes from the copy or the client, capped by what is left of
        the wait.
        """
        timeout = _wait_budget(timeout, WAIT_TIMEOUT, "wait()")
        options = _call_options(None, None, extra_headers, "wait()")
        task_id = _wait_task_id(task)
        terminal, timed_out, stopped = self._poll_to_terminal([task_id], timeout, on_progress, options=options)
        status = _wait_result(task_id, timeout, terminal, timed_out, stopped)
        result = self._verification_from_terminal(status, task_id)
        if isinstance(task, TaskAccepted) and task.idempotent_replayed:
            _mark_replayed(result)
        return result

    def verify_batch_and_wait(
        self,
        *,
        claims: Sequence[VerifyBatchItem | dict[str, Any]],
        webhook_url: str = "",
        language: str = "",
        visibility: str = "",
        depth: str = "",
        supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
        idempotency_key: str | None = None,
        timeout: float = WAIT_TIMEOUT,
        on_progress: Callable[[str, Progress], None] | None = None,
        idempotency: bool = True,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> list[BatchItemResult]:
        """Submit a batch and poll every item to a terminal state.

        Returns one ``BatchItemResult`` per task the batch accepted, **in input
        order**. Never raises on a per-item outcome — a claim that fails, pauses
        for input, or times out becomes a ``BatchItemResult`` with the matching
        ``status`` rather than an exception. (Transport/auth errors on the
        initial submit still raise.) An item whose poll is answered 404 or 410,
        or in another API version (``LenzApiVersionError``), is ``failed`` at
        once, with no ``status_detail``; the other items keep being polled. A
        poll answered 401 / 403 refuses the key itself, so the whole call
        raises ``LenzAuthError``.

        ``on_progress(task_id, progress)`` fires per still-running item per
        round; the ``task_id`` is what tells you which claim moved.

        ``timeout`` defaults to ``WAIT_TIMEOUT`` (300s); items still running
        then come back with ``status="timeout"`` and stay resumable by
        ``task_id``.

        ``idempotency`` / ``idempotency_key``: as on ``verify_batch``.

        ``max_retries``: the submit's retries (each poll is one request and a
        failed poll is read again on the next round). ``extra_headers``: added
        to the submit and to every poll. See :meth:`Lenz.with_options`; the
        timeout of each request comes from the copy or the client, since
        ``timeout`` here is how long to wait.
        """
        timeout = _wait_budget(timeout, WAIT_TIMEOUT, "verify_batch_and_wait()")
        # Checked and snapshotted once: the submit and every poll use these.
        options = _call_options(None, max_retries, extra_headers, "verify_batch_and_wait()")
        key = _call_key(idempotency_key, idempotency)
        with _carrying_key(key):
            accepted = self._verify_batch(
                claims=claims,
                webhook_url=webhook_url,
                language=language,
                visibility=visibility,
                depth=depth,
                supplied_sources=supplied_sources,
                idempotency_key=key,
                max_retries=options.max_retries,
                extra_headers=dict(options.headers),
            )
            ids = [it.task_id for it in accepted.items if it.task_id]
            terminal, timed_out, stopped = self._poll_to_terminal(
                ids, timeout, on_progress, options=_CallOptions(headers=options.headers)
            )

        return _batch_results(accepted, terminal, timed_out, stopped)

    # ── /review: the whole recipe in one call ──

    def review(
        self,
        text: str,
        *,
        verdicts: list[str] | None = None,
        confidence: list[str] | None = None,
        max_checks: int | None = None,
        verifiers: Sequence[VerifierKind] | None = None,
        max_assessments: int | None = None,
        max_verifications: int | None = None,
        depth: str | None = None,
        max_citations: int | None = None,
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
        """Start a review of a draft. Returns at once with a ``review_id``;
        the review takes two to four minutes. Use ``review_and_wait`` to
        block until it ends, or ``get_review`` to read it.

        ``text`` is the draft (up to 50,000 characters; longer text is cut and
        reported as ``summary.input_truncated``), or one public http(s) URL
        (web page, Google Doc, YouTube video, direct ``.pdf`` or ``arxiv.org/pdf/<id>`` URL,
        direct ``.png``/``.jpg``/``.webp`` image URL, or direct ``.mp3``/``.m4a``/``.wav``/``.ogg``/``.webm``
        audio URL).

        ``context`` (optional, 1 to 1,500 characters after trimming): brief
        surrounding text for disambiguation only (resolving pronouns, omitted
        subjects, or scope in a selected excerpt; claims are never extracted
        from it, and it is not evidence — pass full-text reference documents
        in ``supplied_sources`` instead). Not supported when ``text`` is a URL
        or on :meth:`review_file`.

        ``exclude_sources`` (optional): up to 20 ``http(s)`` URLs, DOIs, or
        bare domains to exclude from fact-check web-search evidence (citations
        still inspect the cited page itself). Supported on text drafts, URL
        drafts, and :meth:`review_file`.

        ``max_checks`` (optional, ``>= 1``; no upper cap — checks all extracted
        statements and citations when omitted) caps total checks across all
        verifiers on the review (``fact``, ``citation``, ``math``, ``logic``,
        ``reference``, and ``visual`` on :meth:`review_file`), returning ``findings`` and
        listing anything beyond the budget in ``unchecked`` (check those items
        later with :meth:`continue_review`). ``max_checks=0`` is **deprecated**
        but still accepted: use :meth:`extract` to list statements without
        checking them.

        ``verifiers`` (optional): non-empty subset of ``"fact"``,
        ``"citation"``, ``"math"``, ``"visual"``, ``"logic"``, and ``"reference"`` to run.
        Omit to run all verifiers.

        The granular escalation and per-verifier knobs — ``escalate``,
        ``verdicts``, ``confidence``, ``max_assessments``,
        ``max_verifications``, ``depth`` (accepted as a silent no-op and not
        sent on the wire), and ``max_citations`` — are **deprecated** in
        favour of ``max_checks``; they remain accepted for existing callers
        (``None`` leaves a knob at the server default; ``max_assessments=0``
        with ``max_citations`` runs a citation-only review). When
        ``supplied_sources`` are provided, statements contradicted by a
        supplied source are also escalated.

        Only statements traced directly back to the draft are checked: one
        found nowhere in it, or found with a different figure, is left out.
        Each finding's ``positions`` (and ``ReviewClaim.positions``) says
        where the draft makes it (code point offsets into ``text``; for a URL
        draft, ``None`` offsets and the passage), and ``unchecked`` (plus the
        deprecated ``more_claim_locations``) carries positions for items past
        the budget.

        ``suggest_edits=True`` populates ``suggestion`` (``rewrite`` and
        minimal ``edits`` in the draft's own language; also mirrored on the
        deprecated ``ReviewClaim.suggested_edits``). Suggested edits cost no
        extra checks, and the review completes once they are settled.
        ``False`` sends nothing.

        Checks charged: 1 per statement checked by the fact verifier (fuller
        investigation inside the review is included at 0 extra), 1 per checked
        citation (unreadable or cached citations cost 0), and 1 for a math,
        visual, logic, or reference check only when it surfaces an issue (0 when clean);
        cache hits on your account cost 0. ``credits.charged`` on the review
        reports the total checks spent (wire key stays ``credits``).

        ``webhook_url``: ``None`` (default) sends ``review.completed`` /
        ``review.failed`` to your credential's default webhook URL, ``""``
        sends none, a URL sends them there.

        ``idempotency`` (default ``True``): an ``Idempotency-Key`` is
        generated when you pass none, so a retried submit cannot start a
        second review; a resend with the same key within 24 hours returns the
        same review, and a new key is a new review. Pin your own with
        ``idempotency_key=``, or pass ``idempotency=False`` (since 3.2) to
        send none. Unlike the other calls, a resend that lands while the
        first submit with its key is still being created (409
        ``idempotency_conflict`` naming the ``review_id``) is not an error:
        the review exists, and it is returned as a ``ReviewStarted``
        (``status`` ``"queued"``, ``settled_by_conflict`` ``True`` and
        ``http_status`` 409, since 3.2).

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
        """
        _ = depth  # Deprecated silent no-op retained for 4.x compatibility; not sent on the wire.
        options = _call_options(timeout, max_retries, extra_headers, "review()")
        payload = _review_payload(
            text=text,
            verdicts=verdicts,
            confidence=confidence,
            max_checks=max_checks,
            verifiers=verifiers,
            max_assessments=max_assessments,
            max_verifications=max_verifications,
            max_citations=max_citations,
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
        # A 409 naming the review a resend started settles the call
        # (``_review_started_by_conflict``).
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
            return ReviewStarted.model_validate(body, context=self._results)

    @overload
    def get_review(
        self,
        review_id: str,
        *,
        triage: Sequence[FindingTriage] | None = None,
        run_id: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> ReviewFull: ...

    @overload
    def get_review(
        self,
        review_id: str,
        *,
        view: Literal["full"],
        triage: Sequence[FindingTriage] | None = None,
        run_id: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> ReviewFull: ...

    @overload
    def get_review(
        self,
        review_id: str,
        *,
        view: Literal["issues"],
        run_id: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> ReviewIssues: ...

    def get_review(
        self,
        review_id: str,
        *,
        view: str = "full",
        triage: Sequence[FindingTriage] | None = None,
        run_id: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> ReviewFull | ReviewIssues:
        """Read a review. Pass ``triage=["fix", "review"]`` to filter
        ``findings[]`` server-side (repeatable ``?triage=`` query parameter;
        cannot be combined with ``view="issues"``). ``view="issues"``
        (deprecated) returns ``ReviewIssues`` without ``claims``; the default
        returns ``ReviewFull``.

        ``run_id`` (optional): the continuation run to report in
        ``continuation``. Omit it for the active or most recent one. See
        :meth:`continue_review`.

        Works without an API key for completed ``unlisted`` reviews — the
        server accepts optional Bearer.

        Raises :class:`LenzGoneError` (410) once the account's retention
        period has removed the review.

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
        """
        options = _call_options(timeout, max_retries, extra_headers, "get_review()")
        rid = _segment(review_id, "get_review() needs a review_id.", "review_id")
        params = _review_params(view, triage, run_id)
        if view == "issues":
            return ReviewIssues.model_validate(
                self._request(
                    "GET",
                    f"/reviews/{rid}",
                    params=params,
                    auth_required=False,
                    auth_optional=True,
                    options=options,
                ),
                context=self._results,
            )
        return ReviewFull.model_validate(
            self._request(
                "GET",
                f"/reviews/{rid}",
                params=params,
                auth_required=False,
                auth_optional=True,
                options=options,
            ),
            context=self._results,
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
        """One page of your document reviews, newest first (``GET /reviews``).

        Filter optionally by ``status`` (``"queued"``, ``"running"``,
        ``"completed"``, ``"failed"``, ``"cancelled"``) or inclusive ISO-8601
        ``created_after`` (string or :class:`datetime.datetime`).

        ``page_size`` (optional): items per page, a whole number from 1 to 100
        (``ValueError`` otherwise, before any request). Omitted, the server's
        default (20) applies. The page size served is echoed as
        ``page_size`` on the result.

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
        """
        options = _call_options(timeout, max_retries, extra_headers, "list_reviews()")
        params = _list_reviews_params(
            page=page,
            page_size=page_size,
            status=status,
            created_after=created_after,
        )
        body = self._request("GET", "/reviews", params=params, options=options)
        return ReviewList.model_validate(body, context=self._results)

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
        """Every document review on your account, newest first, page after page
        from ``page`` (default 1).

        Fetches a page only when the items before it have been consumed, reads
        the page size from each response, and stops after a short or empty
        page, once the pages read reach the response's ``total``, or when the
        server answers another page than the one asked for. ``page`` must be
        1 or more (``ValueError``). ``page_size`` (1 to 100, ``ValueError``
        otherwise) is sent on every page request; omitted, the
        server's default (20) applies. Filter optionally by ``status`` or
        ``created_after`` (string or :class:`datetime.datetime`)::

            for item in client.iter_reviews(page_size=100):
                print(item.review_id, item.status)

        Request options (``timeout``, ``max_retries``, ``extra_headers``)
        apply to every page request, and a bad one raises here, before the
        first page: see :meth:`Lenz.with_options`.
        """
        # Checked and snapshotted now: every page is read with these.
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
        """Stop a review (``POST /reviews/{review_id}/cancel``), including the
        verifications it started, or its active continuation. Returns the review
        as it stands afterwards, the full view: ``status`` is ``"cancelled"``.
        Cancelling a continuation leaves the review's own ``status`` unchanged
        and is reported in ``continuation.status``.

        ``run_id`` (optional): cancel only that run, either the ``review_id``
        itself or a continuation's ``run_id``, so a delayed retry never stops a
        newer continuation.

        A review that had already ended, with no active continuation, is
        returned unchanged (``completed`` or ``failed``), and cancelling again
        is safe. What was not delivered is not charged: see ``credits.charged``
        on the result for what the review cost.

        Raises :class:`LenzNotFoundError` (404) for an unknown review or
        another account's, and :class:`LenzGoneError` (410) once the account's
        retention period has removed it.

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.

        Since 3.0.
        """
        options = _call_options(timeout, max_retries, extra_headers, "cancel_review()")
        rid = _segment(review_id, "cancel_review() needs a review_id.", "review_id")
        checked_run_id = _optional_query_str(run_id, "run_id")
        params = {"run_id": checked_run_id} if checked_run_id is not None else None
        path = f"/reviews/{rid}/cancel"
        body = self._request("POST", path, params=params, options=options)
        if not _is_full_review_body(body, review_id):
            raise _unexpected_answer("POST", path, body)
        return ReviewFull.model_validate(body, context=self._results)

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
        """Check what a finished review left open, without resubmitting the
        document (``POST /reviews/{review_id}/continue``). Use
        ``continue_review_and_wait`` to block until the continuation ends.

        With no options, a continuation runs every ``unchecked`` item and
        resumes discovery for any verifier in ``pending_verifiers``, across all
        six verifiers (``fact``, ``citation``, ``math``, ``visual``, ``logic``,
        and ``reference``).

        ``verifiers`` (optional): limit the continuation to a subset of
        verifiers. Cannot be combined with ``item_ids``.

        ``item_ids`` (optional, up to 200): run specific items only. Pass the
        opaque ``item_id`` values (``itm_...``) from ``unchecked``, or from
        failed ``findings`` that were not charged. Cannot be combined with
        ``verifiers``.

        ``max_checks`` (optional, ``>= 1``): caps the checks in this
        continuation. Omit it to run all eligible items.

        Settings come from the original review: ``webhook_url``, visibility,
        language, ``supplied_sources``, and ``exclude_sources``.

        Returns one of two models:

        - ``ReviewContinueAccepted`` (HTTP 202) when the continuation is queued.
          Poll :meth:`get_review` with its ``run_id``; new results join the
          review's ``findings``.
        - ``ReviewFull`` (HTTP 200) when nothing eligible remains, at 0 checks.

        Only one continuation can be active per review: another answers 409
        ``review_running``. If the content needed to continue has expired, the
        call raises :class:`LenzError` (410, ``content_expired``).

        ``idempotency`` (default ``True``): an ``Idempotency-Key`` is generated
        when you pass none, so a retried submit cannot start a second
        continuation. Pin your own with ``idempotency_key=``, or pass
        ``idempotency=False`` to send none.

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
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
                return ReviewContinueAccepted.model_validate(body, context=self._results)
            if not _is_full_review_body(body, review_id):
                raise _unexpected_answer("POST", path, body)
            return ReviewFull.model_validate(body, context=self._results)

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
        """Continue a finished review via ``continue_review(...)`` and, if a
        continuation is queued, poll ``GET /reviews/{review_id}?run_id={run_id}``
        until ``continuation.status`` is ``completed``, ``failed``, or
        ``cancelled``. Returns the updated ``ReviewFull``, or returns it
        immediately when nothing eligible remains.

        Accepts the same options as :meth:`continue_review` (``item_ids``,
        ``verifiers``, ``max_checks``, ``idempotency_key``, ``max_retries``,
        ``extra_headers``, ``idempotency``), plus ``timeout`` (total seconds to
        wait, default 600) and ``on_update`` (called on each intermediate poll).

        Raises :class:`ReviewFailed` when the continuation fails or is
        cancelled, and :class:`ReviewTimeout` when ``timeout`` expires.
        """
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
        """Delete an owned review (``DELETE /reviews/{review_id}``).

        Idempotent: returns ``True`` when the review is deleted or already
        absent (``200`` or ``404``).

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
        """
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
        verdicts: list[str] | None = None,
        confidence: list[str] | None = None,
        max_checks: int | None = None,
        verifiers: Sequence[VerifierKind] | None = None,
        max_assessments: int | None = None,
        max_verifications: int | None = None,
        depth: str | None = None,
        max_citations: int | None = None,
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
        """Start a review (``review(text, ...)``, which documents every option
        but ``timeout`` and ``on_update``) and poll it until it ends.

        Returns the completed ``ReviewFull``: read ``outcome``, then
        ``issues``. Polls on the review's own ``poll_after_seconds`` (never
        faster than every 5 s). ``on_update(review)`` is called on every poll
        whose body changed, so you can show each finding as soon as it is in
        and each update to it as it lands; without it the helper is
        silent.

        Raises :class:`ReviewFailed` when the review ends ``failed`` (its
        ``failure`` says why), and :class:`ReviewTimeout` when
        ``timeout`` seconds pass first: the review keeps running, and the
        error carries its ``review_id`` and the last body read. The clock
        starts once the submit is accepted.

        ``max_retries``: the submit's retries (each poll is one request and a
        failed poll is read again on the next round). ``extra_headers``: added
        to the submit and to every poll. See :meth:`Lenz.with_options`; the
        timeout of each request comes from the copy or the client, since
        ``timeout`` here is how long to wait.
        """
        timeout = _wait_budget(timeout, 600.0, "review_and_wait()")
        _ = depth  # Deprecated silent no-op retained for 4.x compatibility; not sent on the wire.
        # Checked and snapshotted once: the submit and every poll use these.
        options = _call_options(None, max_retries, extra_headers, "review_and_wait()")
        # The key is minted here (as ``review`` would) so the wait's errors carry it too.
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
                verdicts=verdicts,
                confidence=confidence,
                max_assessments=max_assessments,
                max_verifications=max_verifications,
                max_citations=max_citations,
                suggest_edits=suggest_edits,
                language=language,
                webhook_url=webhook_url,
                visibility=visibility,
                idempotency_key=key,
                # Only the options given, so a 2.21 ``review`` override is still called.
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
        """Poll an existing review, or one continuation of it, until it reaches a
        terminal state. Returns the updated ``ReviewFull``.

        With no ``run_id``, polls the review until its ``status`` is
        ``completed``, ``failed``, or ``cancelled``.

        ``run_id`` (optional): wait for that continuation run instead. Polls
        ``GET /reviews/{review_id}?run_id={run_id}`` until
        ``review.continuation.status`` is ``completed``, ``failed``, or
        ``cancelled``. Use it to resume a wait after
        :meth:`continue_review_and_wait` timed out, or to wait for a run started
        with :meth:`continue_review`.

        ``timeout`` is the total seconds to wait (default 600), and ``on_update``
        is called on each intermediate poll.

        Raises :class:`ReviewFailed` when the review or continuation fails or is
        cancelled, and :class:`ReviewTimeout` when ``timeout`` expires. The run
        keeps going server-side after a timeout.
        """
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
        max_assessments: int | None = None,
        max_citations: int | None = None,
        suggest_edits: bool | None = None,
        language: str = "",
        webhook_url: str | None = None,
        visibility: str = "private",
        supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
        exclude_sources: Sequence[str] | None = None,
        escalate: ReviewEscalateInput | dict[str, Any] | None = None,
        verdicts: list[str] | None = None,
        confidence: list[str] | None = None,
        max_verifications: int | None = None,
        depth: str | None = None,
        start_page: int | None = None,
        end_page: int | None = None,
        idempotency_key: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
        idempotency: bool = True,
    ) -> ReviewStarted:
        """Submit a Word (.docx), PDF (.pdf), image (.png, .jpg, .webp), or audio (.mp3, .m4a, .wav, .ogg, .webm) file
        for review via multipart/form-data.

        ``start_page`` / ``end_page`` (optional, PDF only): 1-indexed inclusive
        page bounds (1 to 300, ``start_page <= end_page``) restricting the review
        to a specific page range of a PDF while retaining opening context and
        cited trailing bibliography entries within the 50,000-character limit.

        ``exclude_sources`` (optional): up to 20 ``http(s)`` URLs, DOIs, or
        bare domains to exclude from fact-check web-search evidence (citations
        still inspect the cited page itself).

        ``max_checks`` (optional, ``>= 1``; no upper cap): caps total checks
        across all verifiers on the review; checks all extracted statements and
        citations when omitted. Check anything left in ``unchecked`` later with
        :meth:`continue_review`. ``max_checks=0`` is **deprecated** but still
        accepted: use :meth:`extract_file` to list statements without checking
        them.

        ``verifiers`` (optional): non-empty subset of ``"fact"``,
        ``"citation"``, ``"math"``, ``"visual"``, ``"logic"``, and ``"reference"`` to run.
        Omit to run all verifiers.

        Returns a ``ReviewStarted`` receipt with a ``review_id``.
        """
        options = _call_options(timeout, max_retries, extra_headers, "review_file()")
        files, data = _prepare_review_file_multipart(
            file,
            filename=filename,
            content_type=content_type,
            max_checks=max_checks,
            verifiers=verifiers,
            max_assessments=max_assessments,
            max_citations=max_citations,
            suggest_edits=suggest_edits,
            language=language,
            webhook_url=webhook_url,
            visibility=visibility,
            supplied_sources=supplied_sources,
            exclude_sources=exclude_sources,
            escalate=escalate,
            verdicts=verdicts,
            confidence=confidence,
            max_verifications=max_verifications,
            depth=depth,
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
            return ReviewStarted.model_validate(body, context=self._results)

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
        max_assessments: int | None = None,
        max_citations: int | None = None,
        suggest_edits: bool | None = None,
        language: str = "",
        webhook_url: str | None = None,
        visibility: str = "private",
        supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
        exclude_sources: Sequence[str] | None = None,
        escalate: ReviewEscalateInput | dict[str, Any] | None = None,
        verdicts: list[str] | None = None,
        confidence: list[str] | None = None,
        max_verifications: int | None = None,
        depth: str | None = None,
        start_page: int | None = None,
        end_page: int | None = None,
        idempotency_key: str | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
        idempotency: bool = True,
    ) -> ReviewFull:
        """Submit a Word (.docx), PDF (.pdf), image (.png, .jpg, .webp), or audio (.mp3, .m4a, .wav, .ogg, .webm) file
        for review and poll until it ends.

        Returns the completed ``ReviewFull``.
        """
        timeout = _wait_budget(timeout, 600.0, "review_file_and_wait()")
        _ = depth  # Deprecated silent no-op retained for 4.x compatibility; not sent on the wire.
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
                max_assessments=max_assessments,
                max_citations=max_citations,
                suggest_edits=suggest_edits,
                language=language,
                webhook_url=webhook_url,
                visibility=visibility,
                supplied_sources=supplied_sources,
                escalate=escalate,
                verdicts=verdicts,
                confidence=confidence,
                max_verifications=max_verifications,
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
        """Export the annotated document for a review.

        Returns a ``ReviewExport`` containing ``data`` (bytes), ``filename``, ``content_type``,
        ``format``, and optional ``source``.
        """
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

    # ── /citecheck: the citation check on its own ──

    def citecheck(
        self,
        text: str | None = None,
        *,
        pairs: list[CitationPair] | None = None,
        max_citations: int | None = None,
        language: str = "",
        webhook_url: str | None = None,
        supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
        idempotency_key: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
        idempotency: bool = True,
    ) -> CitecheckStarted:
        """Start a citation check. Returns at once with a ``citecheck_id``;
        use ``citecheck_and_wait`` to block until it ends, or
        ``get_citecheck`` to read it.

        Send exactly one of ``text`` and ``pairs``:

        - ``text``: a draft, up to 50,000 characters, with its links
          (markdown links, bare URLs, ``doi:`` and ``doi.org`` forms, ``[n]``
          markers with a reference list). The first ``max_citations`` (1-20,
          default 20) citations in the draft's order are checked; the rest are
          listed in ``more_citations``.
        - ``pairs``: 1 to 20 statement-source pairs (:class:`CitationPair`),
          each checked as it is. ``max_citations`` does not apply. A pair's
          source is a ``url``, a ``doi`` or a ``cite`` (a source by its
          citation: a legal authority like ``372 U.S. 335``, or a DOI).

        Each check answers: does the cited source say what the statement
        says it does? ``language`` is the language Lenz writes the reasoning
        in; English when omitted. Hints are always in English, and the
        passage and the quote stay verbatim in the page's language.
        ``webhook_url``: ``None`` (default) sends
        ``citecheck.completed`` / ``citecheck.failed`` to your credential's
        default webhook URL, ``""`` sends none, a URL sends them there.

        ``idempotency`` (default ``True``): an ``Idempotency-Key`` is
        generated when you pass none: a resend with the same key within 24
        hours returns the same check. Pin your own with ``idempotency_key=``,
        or pass ``idempotency=False`` (since 3.2) to send none. Unlike the
        other calls, a resend that lands while the first submit with its key
        is still being created (409 ``idempotency_conflict`` naming the
        ``citecheck_id``) is not an error: the check exists, and it is
        returned as a ``CitecheckStarted`` (``status`` ``"queued"``,
        ``settled_by_conflict`` ``True`` and ``http_status`` 409, since 3.2).

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
        """
        options = _call_options(timeout, max_retries, extra_headers, "citecheck()")
        payload = _citecheck_payload(
            text=text,
            pairs=pairs,
            max_citations=max_citations,
            language=language,
            webhook_url=webhook_url,
            supplied_sources=supplied_sources,
        )
        job_key = _job_key(idempotency_key, idempotency)
        headers = _key_header(job_key)
        # A 409 naming the check a resend started settles the call
        # (``_citecheck_started_by_conflict``).
        body = self._recovering(
            _citecheck_started_by_conflict,
            "POST",
            "/citecheck",
            json=payload,
            headers=headers,
            conflict_settles=_names_the_job("citecheck_id"),
            options=options,
        )
        if isinstance(body, CitecheckStarted):
            return body
        with _carrying_key(job_key, unreadable=True):
            return CitecheckStarted.model_validate(body, context=self._results)

    def get_citecheck(
        self,
        citecheck_id: str,
        *,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> Citecheck:
        """Read a citation check. Raises :class:`LenzGoneError` (410) once
        the account's retention period has removed it.

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
        """
        options = _call_options(timeout, max_retries, extra_headers, "get_citecheck()")
        cid = _segment(citecheck_id, "get_citecheck() needs a citecheck_id.", "citecheck_id")
        return Citecheck.model_validate(
            self._request("GET", f"/citechecks/{cid}", options=options), context=self._results
        )

    def cancel_citecheck(
        self,
        citecheck_id: str,
        *,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> Citecheck:
        """Stop a citation check (``POST /citechecks/{citecheck_id}/cancel``).
        Returns the check as it stands afterwards: ``status`` is
        ``"cancelled"``.

        You are charged only for the citations it checked before the cancel;
        the rest are refunded (``credits.charged``). A check that had already
        ended is returned unchanged (``completed`` or ``failed``), and
        cancelling again is safe.

        Raises :class:`LenzNotFoundError` (404) for an unknown check, another
        account's, or the id of a review, and :class:`LenzGoneError` (410) once
        the account's retention period has removed it.

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.

        Since 3.0.
        """
        options = _call_options(timeout, max_retries, extra_headers, "cancel_citecheck()")
        cid = _segment(citecheck_id, "cancel_citecheck() needs a citecheck_id.", "citecheck_id")
        path = f"/citechecks/{cid}/cancel"
        body = self._request("POST", path, options=options)
        if not _is_citecheck_body(body, citecheck_id):
            raise _unexpected_answer("POST", path, body)
        return Citecheck.model_validate(body, context=self._results)

    def citecheck_and_wait(
        self,
        text: str | None = None,
        *,
        timeout: float = 600.0,
        on_update: Callable[[Citecheck], None] | None = None,
        pairs: list[CitationPair] | None = None,
        max_citations: int | None = None,
        language: str = "",
        webhook_url: str | None = None,
        supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
        idempotency_key: str | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
        idempotency: bool = True,
    ) -> Citecheck:
        """Start a citation check (``citecheck(text, ...)``, which documents
        every option but ``timeout`` and ``on_update``) and poll it until
        it ends. Returns the completed :class:`Citecheck`: read ``outcome``,
        then ``citation_issues``.

        Polls on the check's own ``poll_after_seconds`` (never faster than
        every 5 s); ``on_update(check)`` is called on every poll whose body
        changed. Raises :class:`CitecheckFailed` when the check ends
        ``failed``, and :class:`CitecheckTimeout` when ``timeout`` seconds pass
        first: the check keeps running, and the error carries its
        ``citecheck_id`` and the last body read. The clock starts once the
        submit is accepted.

        ``max_retries``: the submit's retries (each poll is one request and a
        failed poll is read again on the next round). ``extra_headers``: added
        to the submit and to every poll. See :meth:`Lenz.with_options`; the
        timeout of each request comes from the copy or the client, since
        ``timeout`` here is how long to wait.
        """
        timeout = _wait_budget(timeout, 600.0, "citecheck_and_wait()")
        # Checked and snapshotted once: the submit and every poll use these.
        options = _call_options(None, max_retries, extra_headers, "citecheck_and_wait()")
        # The key is minted here (as ``citecheck`` would) so the wait's errors carry it too.
        key = _job_key(idempotency_key, idempotency)
        with _carrying_key(key):
            call_kw: dict[str, Any] = {}
            if supplied_sources is not None:
                call_kw["supplied_sources"] = supplied_sources
            started = self.citecheck(
                text,
                pairs=pairs,
                max_citations=max_citations,
                language=language,
                webhook_url=webhook_url,
                idempotency_key=key,
                # Only the options given, so a 2.21 ``citecheck`` override is still called.
                **_given(options),
                **_no_key(key is not None),
                **call_kw,
            )
            logger.info("Submitted citation check: %s", started.citecheck_id)
            return self._wait_citecheck(
                started.citecheck_id,
                timeout=timeout,
                on_update=on_update,
                extra_headers=dict(options.headers),
                replayed=started.idempotent_replayed,
            )

    # ── /check: unified statement verifier ──

    def check(
        self,
        statement: str
        | Sequence[
            str
            | CheckItemInput
            | dict[str, Any]
            | ExtractedStatement
            | ClaimLocation
            | ReviewMoreCitation
            | UncheckedItem
            | Finding
        ]
        | None = None,
        *,
        items: Sequence[
            CheckItemInput
            | dict[str, Any]
            | ExtractedStatement
            | ClaimLocation
            | ReviewMoreCitation
            | UncheckedItem
            | Finding
            | str
        ]
        | None = None,
        statements: Sequence[
            str
            | CheckItemInput
            | dict[str, Any]
            | ExtractedStatement
            | ClaimLocation
            | ReviewMoreCitation
            | UncheckedItem
            | Finding
        ]
        | None = None,
        verifier: VerifierKind | str = "fact",
        suggest_edits: bool | None = None,
        suggest_rewrite: bool | None = None,
        context: str | None = None,
        supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
        exclude_sources: Sequence[str] | None = None,
        review_id: str | None = None,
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
        and return unified ``findings[]``.

        ``verifier="math"`` and ``verifier="logic"`` are **deprecated** here but
        still accepted: use :meth:`review` with ``verifiers=["math"]`` or
        ``verifiers=["logic"]``.

        Pass items via one of ``items=[...]``, ``statements=[...]``, or
        positional ``statement`` (strings, ``CheckItemInput`` dicts,
        ``ExtractedStatement``, ``ClaimLocation``, ``ReviewMoreCitation``,
        ``UncheckedItem``, or ``Finding``). Fact checking is adaptive and takes
        no ``depth`` parameter: HTTP ``200`` when settled within the request
        window, or ``202`` when an async investigation is queued or running
        (use ``check_and_wait`` to poll ``GET /checks/{check_id}``
        automatically, or pass ``wait=False`` to return immediately).

        Options:
        - ``suggest_edits=True`` populates ``suggestion`` (``rewrite``, plus
          minimal ``edits`` when linked to a review) on findings where the
          evidence establishes a correction, at no extra check (not emitted for
          ``verifier="citation"``; pass ``suggest_edits=False`` explicitly to
          opt out on ``review_id``-linked checks). ``suggest_rewrite`` is a
          **deprecated** alias for ``suggest_edits`` (passing both with
          conflicting values raises ``ValueError``).
        - ``context`` supplies up to 1,000 characters of entity/scope
          disambiguation on ``verifier="fact"`` (not treated as evidence) or up
          to 10,000 characters of surrounding text on the deprecated ``math``
          and ``logic`` (rejected on ``citation``).
        - ``exclude_sources`` excludes up to 20 ``http(s)`` URLs, DOIs, or bare
          domains (``"example.com"``) from ``fact`` retrieval (rejected on
          non-``fact`` verifiers).
        - ``supplied_sources`` passes up to 50 caller-supplied reference
          documents (500,000 total characters).
        - ``review_id`` and per-item ``review_index`` are **deprecated** in
          favour of :meth:`continue_review`, which takes ``item_ids``. They
          still run the check in the context of an existing review and record
          the findings back onto it. Pass ``UncheckedItem``s from
          ``review.unchecked`` or checkable ``Finding``s from that review, not
          standalone ``/check`` findings. ``context``, ``exclude_sources``, and
          ``supplied_sources`` are rejected when ``review_id`` is set because
          the check inherits them from the review.

        Pricing: 1 check per item, whether or not an issue is found (cached
        answers, unchecked citations and failed rows cost 0).
        """
        options = _call_options(timeout, max_retries, extra_headers, "check()")
        payload = _check_payload(
            statement=statement,
            items=items,
            statements=statements,
            verifier=verifier,
            suggest_edits=suggest_edits,
            suggest_rewrite=suggest_rewrite,
            context=context,
            supplied_sources=supplied_sources,
            exclude_sources=exclude_sources,
            review_id=review_id,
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
            floor=ASSESS_TIMEOUT,
        )
        if isinstance(body, Check):
            return body
        with _carrying_key(job_key, unreadable=True):
            return Check.model_validate(body, context=self._results)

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
        """List checks on your account, newest first (``GET /checks``).

        Filter optionally by ``verifier`` (``"fact"``, ``"citation"``,
        ``"math"``, ``"logic"``), parent ``review_id``, ``status``
        (``"queued"``, ``"running"``, ``"completed"``, ``"failed"``,
        ``"cancelled"``), or ISO-8601 ``created_after`` (string or
        :class:`datetime.datetime`). ``page_size`` must be between 1 and 100
        (default 20; pass ``None`` to omit and use the server default).

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
        """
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
        return CheckListPage.model_validate(body, context=self._results)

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
        return Check.model_validate(self._request("GET", f"/checks/{cid}", options=options), context=self._results)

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
        return Check.model_validate(body, context=self._results)

    def delete_check(
        self,
        check_id: str,
        *,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> bool:
        """Delete an owned check (``DELETE /checks/{check_id}``).

        Idempotent: returns ``True`` when the check is deleted or already
        absent (``200`` or ``404``).

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
        """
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
        """List Covered Verification warranty certificates held by your
        account, newest first (``GET /certificates``).

        Filter optionally by ``status`` (``"covered"``,
        ``"pending_timestamp"``, ``"withdrawn"``), ``review_id``, ``check_id``,
        or ISO-8601 ``created_after`` (string or :class:`datetime.datetime`).
        ``page_size`` must be between 1 and 100 (default 20; pass ``None`` to
        omit and use the server default).

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
        """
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
        return CertificateListPage.model_validate(body, context=self._results)

    def get_certificate(
        self,
        certificate_id: str,
        *,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> Certificate:
        """Download a Covered Verification warranty certificate by ID
        (``GET /certificates/{certificate_id}``).

        The returned :class:`Certificate` is byte-identical to the public
        ``/certificate/<certificate_id>.json`` document (access the exact JSON
        dict on ``cert.raw``) and verifies offline with the published
        open-source checker. Serves issued, pending-timestamp, withdrawn,
        purged-parent, and rotated certificates held by your account.

        Raises :class:`LenzNotFoundError` (HTTP 404) when no certificate with
        ``certificate_id`` is held by your account.

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
        """
        options = _call_options(timeout, max_retries, extra_headers, "get_certificate()")
        cid = _segment(certificate_id, "get_certificate() needs a certificate_id.", "certificate_id")
        body = self._request("GET", f"/certificates/{cid}", options=options)
        return Certificate.model_validate(body, context=self._results)

    def check_and_wait(
        self,
        statement: str
        | Sequence[
            str
            | CheckItemInput
            | dict[str, Any]
            | ExtractedStatement
            | ClaimLocation
            | ReviewMoreCitation
            | UncheckedItem
            | Finding
        ]
        | None = None,
        *,
        timeout: float = 600.0,
        on_update: Callable[[Check], None] | None = None,
        items: Sequence[
            CheckItemInput
            | dict[str, Any]
            | ExtractedStatement
            | ClaimLocation
            | ReviewMoreCitation
            | UncheckedItem
            | Finding
            | str
        ]
        | None = None,
        statements: Sequence[
            str
            | CheckItemInput
            | dict[str, Any]
            | ExtractedStatement
            | ClaimLocation
            | ReviewMoreCitation
            | UncheckedItem
            | Finding
        ]
        | None = None,
        verifier: VerifierKind | str = "fact",
        suggest_edits: bool | None = None,
        suggest_rewrite: bool | None = None,
        context: str | None = None,
        supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
        exclude_sources: Sequence[str] | None = None,
        review_id: str | None = None,
        language: str = "",
        visibility: str = "",
        webhook_url: str | None = None,
        wait: bool | None = None,
        idempotency_key: str | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
        idempotency: bool = True,
    ) -> Check:
        """Submit a check via ``check(...)`` and, if queued or running, poll
        ``GET /checks/{check_id}`` until it completes.

        Accepts the same item and verifier options as :meth:`check`
        (``verifier``, ``suggest_edits``, ``context``, ``exclude_sources``,
        ``supplied_sources``, ``language``, ``visibility``, ``webhook_url``,
        ``wait``), plus ``timeout`` (seconds, default 600) and ``on_update``
        (called on each intermediate poll).

        **Deprecated** but still accepted: ``verifier="math"`` and
        ``verifier="logic"`` (use :meth:`review` with ``verifiers=["math"]`` or
        ``verifiers=["logic"]``), ``review_id`` (use
        :meth:`continue_review_and_wait`), and ``suggest_rewrite`` (an alias for
        ``suggest_edits``).

        Raises :class:`CheckFailed` when the check fails or is cancelled, and
        :class:`CheckTimeout` when ``timeout`` expires."""
        timeout = _wait_budget(timeout, 600.0, "check_and_wait()")
        options = _call_options(None, max_retries, extra_headers, "check_and_wait()")
        key = _job_key(idempotency_key, idempotency)
        with _carrying_key(key):
            call_kw: dict[str, Any] = {}
            if suggest_edits is not None:
                call_kw["suggest_edits"] = suggest_edits
            if suggest_rewrite is not None:
                call_kw["suggest_rewrite"] = suggest_rewrite
            if context is not None:
                call_kw["context"] = context
            if supplied_sources is not None:
                call_kw["supplied_sources"] = supplied_sources
            if exclude_sources is not None:
                call_kw["exclude_sources"] = exclude_sources
            if review_id is not None:
                call_kw["review_id"] = review_id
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

    def _wait_check(
        self,
        check_id: str,
        *,
        timeout: float,
        on_update: Callable[[Check], None] | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
        replayed: bool = False,
    ) -> Check:
        """The poll loop behind ``check_and_wait``."""
        path, parse, timed_out = _check_job(check_id, timeout, self._results)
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

    def _wait_citecheck(
        self,
        citecheck_id: str,
        *,
        timeout: float,
        on_update: Callable[[Citecheck], None] | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
        replayed: bool = False,
    ) -> Citecheck:
        """The poll loop behind ``citecheck_and_wait`` (and ``lenz citecheck --resume``)."""
        path, parse, timed_out = _citecheck_job(citecheck_id, timeout, self._results)
        return self._wait_job(
            path,
            timeout=timeout,
            on_update=on_update,
            parse=parse,
            failed=_citecheck_failed,
            timed_out=timed_out,
            options=_call_options(None, None, extra_headers, "citecheck_and_wait()"),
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
        """The poll loop behind ``review_and_wait`` (and ``lenz review --resume``)."""
        path, parse, timed_out = _review_job(review_id, timeout, self._results)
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
        """The poll loop behind ``continue_review_and_wait`` (and ``lenz review --continue``)."""
        path, params, parse, timed_out = _review_continuation_job(review_id, run_id, timeout, self._results)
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
        """The poll loop behind every ``*_and_wait`` of an async job (a review,
        a citation check).

        Like the verification poll, it always reads once more at the deadline
        before giving up. A failed read (a 5xx, a network error, a 429) is
        retried on the next round, after the wait the server stated if it
        stated one, rather than raised; anything else (404, 403, 410) raises.
        ``parse`` returns the job's model, or ``None`` for a 200 that is not
        this job's body (a failed poll).
        """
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
            # One request per poll, bounded by what is left of the deadline:
            # the client's own retry ladder inside a poll could run minutes
            # past it. A failed poll is retried on the next round instead.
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

    # ── poll engine (shared by wait + verify_batch_and_wait) ──

    def _poll_to_terminal(
        self,
        task_ids: list[str],
        timeout: float,
        on_progress: Callable[[str, Progress], None] | None = None,
        *,
        options: _CallOptions = _NO_OPTIONS,
    ) -> tuple[dict[str, TaskStatus], set[str], dict[str, LenzError]]:
        """Round-robin poll ``task_ids`` until each reaches a terminal state
        (completed / needs_input / failed / cancelled) or the deadline elapses.

        Returns ``(terminal_by_id, timed_out_ids, stopped_by_id)``. A timed-out
        task has no ``TaskStatus`` — ``"timeout"`` is a client-side concept,
        never a wire status — so it lands in the second set, not the dict.

        No poll starts once the deadline is spent, not even within a round:
        the ids left are timed out. The one exception is ``timeout <= 0``,
        which reads every status once, as in 2.x. Each poll is
        ONE request whose timeout is what is left of the deadline, at most the
        client's own timeout (``_poll_timeout``): the client's own retry
        ladder inside a poll could run minutes past it, so a failed poll is
        retried on the next round instead. Backoff reuses the existing 2/4/8/8…s sequence; the 10s cap
        is currently unreachable and kept only to preserve identical timing.

        A per-id poll that fails with a 5xx, a 429, a network failure or any
        other error a later poll can change does not abort the other ids: that
        id stays pending and is polled next round (after the wait the server
        stated, if it stated one), so a persistent one surfaces as a timeout
        once the deadline passes. An error no later poll can change for that
        id stops it at once and lands in ``stopped_by_id``: a 410
        (``LenzGoneError``, retention removed it), a 404
        (``LenzNotFoundError``) and a version error (``LenzApiVersionError``).
        A 401 / 403 (``LenzAuthError``) refuses the key itself, so it is raised
        for the whole wait. ``wait`` raises a stopped id's error.

        ``on_progress(task_id, progress)`` fires once per still-running poll.
        It takes the id as well as the object because this loop round-robins a
        whole batch — without it a caller cannot tell which claim moved. An
        exception inside the callback must not kill the poll, so it is logged
        at DEBUG and swallowed: a library has no business writing to a caller's
        stderr for a bug in their own callback, and DEBUG keeps it silent
        under default configuration while still being findable.

        The server's ``progress.poll_after_seconds`` replaces the fixed 2/4/8…
        ladder when it is present and sane; garbage falls back to the ladder.
        """
        poll = TaskPoll(task_ids, timeout, time.monotonic())
        while poll.pending:
            for task_id in poll.start_round():
                remaining = poll.may_poll(task_id, time.monotonic())
                if remaining is None:
                    continue
                try:
                    body = self._request(
                        "GET",
                        _status_path(task_id),
                        max_retries=0,
                        timeout=self._poll_timeout(remaining),
                        options=options,
                    )
                    status = TaskStatus.model_validate(body, context=self._results)
                except LenzError as exc:
                    if poll.failed(task_id, exc):
                        raise
                    continue
                if poll.answered(task_id, status) and on_progress is not None:
                    try:
                        # A copy — a caller must not be able to mutate our state.
                        on_progress(task_id, _progress_copy(status))
                    except Exception:
                        logger.debug("on_progress callback raised for task %s", task_id, exc_info=True)
            if poll.round_done():
                break
            sleep_for = poll.next_sleep(time.monotonic())
            if sleep_for is None:
                break
            time.sleep(sleep_for)
        return poll.results()

    def _verification_from_terminal(self, status: TaskStatus, task_id: str) -> Verification:
        """Map a terminal ``TaskStatus`` to a ``Verification`` or raise the
        matching typed error. Shared by ``wait`` (and thus ``verify_and_wait``)."""
        return _verification_from_terminal(status, task_id)

    # ── account ──

    def usage(
        self,
        *,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> Usage:
        """The account's plan, check balance (``credits`` on the wire) and
        per-capability usage.

        Request options (``timeout``, ``max_retries``, ``extra_headers``):
        see :meth:`Lenz.with_options`.
        """
        options = _call_options(timeout, max_retries, extra_headers, "usage()")
        body = self._request("GET", "/me/usage", options=options)
        return Usage.model_validate(body, context=self._results)

    # ── verb-level submit helpers (used by the verify namespace) ──

    def _verify_submit(
        self,
        *,
        claim: str = "",
        text: str = "",
        source_url: str = "",
        webhook_url: str = "",
        language: str = "",
        visibility: str = "",
        depth: str = "",
        supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
        idempotency_key: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> TaskAcceptedResult:
        options = _call_options(timeout, max_retries, extra_headers, "verify()")
        payload = _verify_payload(
            claim=claim,
            text=text,
            source_url=source_url,
            webhook_url=webhook_url,
            language=language,
            visibility=visibility,
            depth=depth,
            supplied_sources=supplied_sources,
        )
        headers = _key_header(idempotency_key)
        with _carrying_key(idempotency_key, unreadable=True):
            body = self._request("POST", "/verify", json=payload, headers=headers, options=options)
            return TaskAcceptedResult.model_validate(body, context=self._results)

    def _verify_batch(
        self,
        *,
        claims: Sequence[VerifyBatchItem | dict[str, Any]],
        webhook_url: str = "",
        language: str = "",
        visibility: str = "",
        depth: str = "",
        supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
        idempotency_key: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> BatchAccepted:
        options = _call_options(timeout, max_retries, extra_headers, "verify_batch()")
        payload = _batch_payload(
            claims=claims,
            webhook_url=webhook_url,
            language=language,
            visibility=visibility,
            depth=depth,
            supplied_sources=supplied_sources,
        )
        headers = _key_header(idempotency_key)
        with _carrying_key(idempotency_key, unreadable=True):
            body = self._request("POST", "/verify/batch", json=payload, headers=headers, options=options)
            return _read_batch_accepted(body, self._results)

    def _poll_timeout(self, remaining: float) -> httpx.Timeout | None:
        """The timeouts of one poll request: each phase (connect, read, write,
        pool) the copy or the client in use configured, capped by what is left of the
        wait's deadline (an unbounded phase gets just that). Past the deadline
        (only a ``timeout <= 0`` wait polls then) ``None``: the copy's or the client's own.

        Reads the client actually in use, so ``Lenz(timeout=None)``, an
        ``httpx.Timeout`` and an ``httpx.Client`` passed as ``http_client=``
        all work, and so does a copy's timeout (``with_options``)."""
        return _core_poll_timeout(self._options.timeout, self._client_timeout(), remaining)

    def _client_timeout(self) -> httpx.Timeout:
        """The client's own timeout: the constructor's when it was given with a
        borrowed ``http_client=`` (sent on each request), else the timeout of
        the ``httpx`` client in use."""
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
            return _extracted(body, locate=locate, context=self._results)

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
            return _extracted(body, locate=locate, context=self._results)

    def _assess(
        self,
        *,
        text: str = "",
        claims: list[str] | None = None,
        language: str = "",
        suggest_rewrite: bool = False,
        timeout: float | httpx.Timeout | None = None,
        idempotency_key: str | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> AssessResponse:
        options = _call_options(timeout, max_retries, extra_headers, "assess()")
        payload = _assess_payload(text=text, claims=claims, language=language, suggest_rewrite=suggest_rewrite)
        headers = _key_header(idempotency_key)
        with _carrying_key(idempotency_key, unreadable=True):
            body = self._request(
                "POST", "/assess", json=payload, headers=headers, options=options, floor=ASSESS_TIMEOUT
            )
            return AssessResponse.model_validate(body, context=self._results)

    def _select(
        self,
        task_id: str,
        *,
        texts: list[str],
        idempotency_key: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> BatchAccepted:
        options = _call_options(timeout, max_retries, extra_headers, "select()")
        tid = _segment(task_id, "select() needs a task_id.", "task_id")
        headers = _key_header(idempotency_key)
        with _carrying_key(idempotency_key, unreadable=True):
            body = self._request(
                "POST", f"/verify/{tid}/select", json={"texts": texts}, headers=headers, options=options
            )
            return _read_batch_accepted(body, self._results)

    def _get_status(
        self,
        task_id: str,
        *,
        timeout: float | httpx.Timeout | None = None,
        max_retries: int | None = None,
        extra_headers: Mapping[str, str | None] | None = None,
    ) -> TaskStatus:
        options = _call_options(timeout, max_retries, extra_headers, "get_status()")
        tid = _segment(task_id, "get_status() needs a task_id.", "task_id")
        body = self._request("GET", f"/verify/status/{tid}", options=options)
        return _read_status(body, self._results)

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
        """One API call, with the retry ladder. Every ``LenzError`` it raises
        carries the ``Idempotency-Key`` it sent (``exc.idempotency_key``).

        ``options`` are the call's request options and ``floor`` the minimum
        an inherited timeout gets (``_resolve``). ``timeout`` and
        ``max_retries`` are the SDK's own settings for one request (a wait's
        polls): when set they win over every option."""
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
        # Lone surrogates out, so the body encodes (the same bytes as Node's).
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
                # The request could never be sent (a bad URL or scheme, a
                # request httpx refuses to write), or its answer could not be
                # read: not a network failure, so never retried.
                raise _not_sendable(exc, method, path) from exc
            except httpx.TransportError as exc:
                # Worth sending again, unless this was the last attempt.
                last_exc = exc
                time.sleep(_after_transport_error(exc, attempt, retries, method, path))
                continue
            done, value = _after_response(
                response, attempt, retries, method, path, req_headers, conflict_settles, self._legacy_aliases
            )
            if done:
                return value  # type: ignore[return-value]
            time.sleep(value)
        raise _exhausted(last_exc, method, path)

    def _recovering(self, recover: Callable[[LenzError], Any], method: str, path: str, **kwargs: Any) -> Any:
        """``_request``, where an error ``recover`` reads as an answer (not
        ``None``) settles the call with that answer: the per-operation
        recoveries of ``_core`` (an already-deleted verification, a 409 naming
        the job a resend started)."""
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
        """Request sending multipart/form-data with retry ladder."""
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
            has_body=False,  # Let httpx set multipart Content-Type with boundary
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
            done, value = _after_response(
                response, attempt, retries, method, path, req_headers, conflict_settles, self._legacy_aliases
            )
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
        """Request returning raw httpx.Response for binary endpoints (like docx download)."""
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

            done, value = _after_response(
                response, attempt, retries, method, path, req_headers, None, self._legacy_aliases
            )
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
    "VerifyBatchItem",
]
