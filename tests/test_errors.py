"""Pin the table-driven HTTP status -> exception mapping for canonical 2027-02-01."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

import lenz_io
from lenz_io import (
    CheckFailed,
    CheckTimeout,
    Lenz,
    LenzAPIError,
    LenzApiVersionError,
    LenzAuthError,
    LenzConnectionError,
    LenzError,
    LenzGoneError,
    LenzNotFoundError,
    LenzPipelineError,
    LenzQuotaExceededError,
    LenzRateLimitError,
    LenzRequestTimeoutError,
    LenzTimeoutError,
    LenzUpstreamUnavailableError,
    LenzValidationError,
    LenzWebhookSignatureError,
    ReviewFailed,
    ReviewTimeout,
)
from lenz_io.errors import map_response_to_error


def _body(payload: dict) -> bytes:
    return json.dumps(payload).encode()


class TestMapResponseToError:
    def test_401_maps_to_auth_error(self) -> None:
        e = map_response_to_error(401, _body({"detail": "bad key"}), {"X-Request-ID": "rq1"})
        assert isinstance(e, LenzAuthError)
        assert e.request_id == "rq1"
        assert "/docs/auth" in e.doc_url
        assert e.status_code == 401

    def test_403_maps_to_auth_error(self) -> None:
        e = map_response_to_error(403, _body({"detail": "forbidden"}), {})
        assert isinstance(e, LenzAuthError)

    def test_402_maps_to_quota_error_with_the_full_envelope(self) -> None:
        e = map_response_to_error(
            402,
            _body(
                {
                    "detail": "No remaining checks.",
                    "code": "no_credits",
                    "upgrade_url": "https://lenz.io/plans",
                    "remaining": 0,
                    "resets_at": "2027-03-01T00:00:00+00:00",
                }
            ),
            {},
        )
        assert isinstance(e, LenzQuotaExceededError)
        assert e.code == "no_credits"
        assert e.upgrade_url == "https://lenz.io/plans"
        assert e.remaining == 0
        assert e.resets_at == "2027-03-01T00:00:00+00:00"
        assert not isinstance(e, LenzAuthError)

    def test_402_remaining_is_none_when_the_server_omits_it(self) -> None:
        e = map_response_to_error(402, _body({"detail": "out", "code": "no_credits"}), {})
        assert isinstance(e, LenzQuotaExceededError)
        assert e.remaining is None
        assert e.resets_at is None
        assert e.requested is None
        assert e.credit_balance is None
        assert e.cost is None

    def test_402_carries_the_credit_pool_and_the_calls_price(self) -> None:
        e = map_response_to_error(
            402,
            _body(
                {
                    "detail": "No remaining checks.",
                    "code": "no_credits",
                    "remaining": 0,
                    "credits_remaining": 4,
                    "cost": 10,
                }
            ),
            {},
        )
        assert isinstance(e, LenzQuotaExceededError)
        assert e.remaining == 0
        assert e.credit_balance == 4
        assert e.cost == 10
        assert not hasattr(e, "credits_remaining")

    def test_402_derives_remaining_when_only_pool_and_cost_sent(self) -> None:
        e = map_response_to_error(
            402,
            _body({"detail": "out", "code": "no_credits", "credits_remaining": 9, "cost": 3}),
            {},
        )
        assert isinstance(e, LenzQuotaExceededError)
        assert e.remaining == 3
        assert e.credit_balance == 9
        assert e.cost == 3

    def test_402_requested_echoed_for_shortfall(self) -> None:
        e = map_response_to_error(
            402,
            _body({"detail": "too big", "code": "no_credits", "requested": 5, "remaining": 2}),
            {},
        )
        assert isinstance(e, LenzQuotaExceededError)
        assert e.requested == 5
        assert e.remaining == 2

    def test_blank_strings_are_unknown_not_zero(self) -> None:
        e = map_response_to_error(402, _body({"detail": "out", "remaining": "  "}), {})
        assert isinstance(e, LenzQuotaExceededError)
        assert e.remaining is None

    def test_malformed_code_and_upgrade_url_do_not_stringify(self) -> None:
        e = map_response_to_error(402, _body({"detail": "out", "code": 42, "upgrade_url": {"a": 1}}), {})
        assert isinstance(e, LenzQuotaExceededError)
        assert e.code == ""
        assert e.upgrade_url == ""

    def test_403_is_always_an_auth_error_even_with_a_quota_code(self) -> None:
        e = map_response_to_error(
            403,
            _body({"detail": "No remaining checks.", "code": "no_credits"}),
            {},
        )
        assert isinstance(e, LenzAuthError)
        assert not isinstance(e, LenzQuotaExceededError)
        assert e.code == "no_credits"

    def test_code_is_carried_on_the_base_error(self) -> None:
        e = map_response_to_error(429, _body({"detail": "slow", "code": "extract_daily_limit"}), {})
        assert e.code == "extract_daily_limit"

    def test_422_maps_to_validation_error_with_field_errors(self) -> None:
        body = _body({"detail": [{"loc": ["text"], "msg": "required", "type": "missing"}]})
        e = map_response_to_error(422, body, {})
        assert isinstance(e, LenzValidationError)
        assert len(e.errors) == 1
        assert e.errors[0]["msg"] == "required"

        body2 = _body({"detail": "bad", "errors": [{"loc": ["verifiers"], "msg": "invalid"}]})
        e2 = map_response_to_error(422, body2, {})
        assert isinstance(e2, LenzValidationError)
        assert e2.errors[0]["loc"] == ["verifiers"]

    def test_422_page_unreadable_sets_fix_and_non_retryable(self) -> None:
        e = map_response_to_error(
            422,
            _body({"detail": "Could not read page.", "code": "page_unreadable"}),
            {},
        )
        assert isinstance(e, LenzValidationError)
        assert e.retryable is False
        assert "Paste the page's text instead." in e.fix

    def test_429_maps_to_rate_limit_error_with_retry_after(self) -> None:
        e = map_response_to_error(429, _body({"detail": "slow down"}), {"Retry-After": "30"})
        assert isinstance(e, LenzRateLimitError)
        assert e.retry_after == 30

    def test_429_picks_retry_after_from_body_when_header_absent(self) -> None:
        e = map_response_to_error(429, _body({"detail": "slow", "retry_after": 12}), {})
        assert isinstance(e, LenzRateLimitError)
        assert e.retry_after == 12
        assert e.reset_in_seconds == 12

    def test_429_reads_reset_in_seconds(self) -> None:
        e = map_response_to_error(
            429,
            _body({"detail": "capped", "code": "extract_daily_limit", "limit": 1000, "reset_in_seconds": 7200}),
            {},
        )
        assert isinstance(e, LenzRateLimitError)
        assert e.retry_after == 7200
        assert e.reset_in_seconds == 7200
        assert e.limit == 1000
        assert e.code == "extract_daily_limit"

    def test_429_blank_and_unparseable_retry_after_fall_through(self) -> None:
        e1 = map_response_to_error(429, _body({"detail": "slow", "reset_in_seconds": 42}), {"Retry-After": ""})
        assert isinstance(e1, LenzRateLimitError) and e1.retry_after == 42

        e2 = map_response_to_error(
            429,
            _body({"detail": "slow", "reset_in_seconds": 42}),
            {"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"},
        )
        assert isinstance(e2, LenzRateLimitError) and e2.retry_after == 42

    def test_429_with_no_wait_anywhere_is_zero(self) -> None:
        e = map_response_to_error(429, _body({"detail": "slow"}), {"Retry-After": ""})
        assert isinstance(e, LenzRateLimitError)
        assert e.retry_after == 0
        assert e.reset_in_seconds is None

    def test_429_carries_upgrade_url(self) -> None:
        e = map_response_to_error(
            429,
            _body({"detail": "capped", "reset_in_seconds": 60, "upgrade_url": "https://lenz.io/plans"}),
            {},
        )
        assert isinstance(e, LenzRateLimitError)
        assert e.upgrade_url == "https://lenz.io/plans"

    def test_410_purged_is_its_own_error(self) -> None:
        e = map_response_to_error(
            410,
            _body(
                {
                    "detail": "This review is no longer available.",
                    "code": "purged",
                    "purged_at": "2027-02-15T10:00:00+00:00",
                }
            ),
            {"X-Request-ID": "rq410"},
        )
        assert isinstance(e, LenzGoneError)
        assert e.code == "purged"
        assert e.purged_at == "2027-02-15T10:00:00+00:00"
        assert e.status_code == 410
        assert e.request_id == "rq410"
        assert "retry" not in e.fix.lower()

    def test_410_without_purged_at_or_malformed_reads_none(self) -> None:
        e1 = map_response_to_error(410, _body({"code": "purged"}), {})
        assert isinstance(e1, LenzGoneError) and e1.purged_at is None
        e2 = map_response_to_error(410, _body({"code": "purged", "purged_at": 42}), {})
        assert isinstance(e2, LenzGoneError) and e2.purged_at is None

    def test_410_without_purged_code_stays_plain(self) -> None:
        for body in ({}, {"code": "content_expired"}, {"detail": "Gone."}):
            e = map_response_to_error(410, _body(body), {})
            assert type(e) is LenzError
            assert e.status_code == 410

    def test_gone_is_not_a_not_found(self) -> None:
        e = map_response_to_error(404, _body({"detail": "Not found."}), {})
        assert not isinstance(e, LenzGoneError)

    def test_409_stays_plain_error(self) -> None:
        for payload in (
            {"detail": "A request with this Idempotency-Key is already in progress.", "code": "idempotency_conflict"},
            {"detail": "A run is already in progress.", "code": "review_running"},
        ):
            e = map_response_to_error(409, _body(payload), {})
            assert type(e) is LenzError

    def test_5xx_maps_to_api_error_and_503_upstream_codes(self) -> None:
        e = map_response_to_error(503, _body({"detail": "unavailable"}), {"x-request-id": "rq2"})
        assert type(e) is LenzAPIError
        assert e.request_id == "rq2"

        e_up = map_response_to_error(503, _body({"detail": "busy", "code": "capacity", "retry_after_seconds": 30}), {})
        assert isinstance(e_up, LenzUpstreamUnavailableError)
        assert e_up.retry_after == 30

        e_int = map_response_to_error(500, _body({"detail": "boom", "code": "internal"}), {})
        assert isinstance(e_int, LenzAPIError)
        assert e_int.retryable is False
        assert "will not help" in e_int.fix

    def test_unknown_status_falls_through_to_base(self) -> None:
        e = map_response_to_error(418, _body({"detail": "i'm a teapot"}), {})
        assert type(e) is LenzError

    def test_malformed_body_does_not_explode(self) -> None:
        e = map_response_to_error(500, b"not json {", {})
        assert isinstance(e, LenzAPIError)
        assert e.message

    def test_str_includes_fix_and_doc_url_and_request_id(self) -> None:
        e = map_response_to_error(401, _body({"detail": "bad key"}), {"X-Request-ID": "rq_abc"})
        s = str(e)
        assert "Cause:" in s and "Fix:" in s and "Docs:" in s and "rq_abc" in s


@pytest.mark.parametrize(
    ("status", "expected_cls"),
    [
        (401, LenzAuthError),
        (403, LenzAuthError),
        (402, LenzQuotaExceededError),
        (404, LenzNotFoundError),
        (422, LenzValidationError),
        (429, LenzRateLimitError),
        (500, LenzAPIError),
        (502, LenzAPIError),
        (503, LenzAPIError),
        (504, LenzAPIError),
    ],
)
def test_status_to_class_table(status: int, expected_cls: type[LenzError]) -> None:
    e = map_response_to_error(status, b"{}", {})
    assert isinstance(e, expected_cls)


def test_errors_all_lists_every_public_error_class_and_constant() -> None:
    import inspect

    from lenz_io import errors

    public_classes = {
        name
        for name, obj in vars(errors).items()
        if inspect.isclass(obj) and issubclass(obj, Exception) and obj.__module__ == errors.__name__
    }
    assert public_classes <= set(errors.__all__)
    assert {"LenzGoneError", "LenzUpstreamUnavailableError", "UPSTREAM_503_CODES"} <= set(errors.__all__)
    for name in errors.__all__:
        assert hasattr(errors, name), name


NOT_FOUND_FIX = (
    "Check the id or key the call names: nothing with it is visible to this credential. Retrying will not help."
)


class TestNotFound:
    def test_404_is_its_own_error_and_still_a_lenz_error(self) -> None:
        e = map_response_to_error(404, _body({"detail": "Not found."}), {"X-Request-ID": "rq9"})
        assert type(e) is LenzNotFoundError
        assert isinstance(e, LenzError)
        assert not isinstance(e, (LenzGoneError, LenzAPIError))
        assert e.status_code == 404
        assert e.request_id == "rq9"

    def test_404_keeps_its_message_and_says_what_to_check(self) -> None:
        e = map_response_to_error(404, _body({"detail": "Not found."}), {})
        assert e.message == "Not found."
        assert e.fix == NOT_FOUND_FIX
        assert (
            str(e)
            == f"Not found.\n  Cause:  Not found.\n  Fix:    {NOT_FOUND_FIX}\n  Docs:   https://lenz.io/docs/errors"
        )

    def test_404_without_a_body(self) -> None:
        e = map_response_to_error(404, b"", {})
        assert e.message == "HTTP 404"


class TestConnectionErrors:
    def _fail(self, exc: Exception) -> LenzError:
        with respx.mock(base_url="https://lenz.io/api/v1") as r:
            r.get("/me/usage").mock(side_effect=exc)
            with Lenz(api_key="lenz_test", max_retries=0) as client:
                try:
                    client.usage()
                except LenzError as caught:
                    return caught
        raise AssertionError("no error raised")

    def test_network_failure_is_connection_error(self) -> None:
        cause = httpx.ConnectError("connection refused")
        e = self._fail(cause)
        assert type(e) is LenzConnectionError
        assert isinstance(e, LenzAPIError)
        assert not isinstance(e, (LenzRequestTimeoutError, LenzTimeoutError))
        assert e.__cause__ is cause
        assert e.retryable is True

    def test_transport_timeout_is_request_timeout_not_job_timeout(self) -> None:
        e = self._fail(httpx.ReadTimeout("timed out"))
        assert type(e) is LenzRequestTimeoutError
        assert isinstance(e, LenzConnectionError)
        assert not isinstance(e, LenzTimeoutError)
        assert e.retryable is True


class TestRetryable:
    @pytest.mark.parametrize(
        ("status", "body", "expected"),
        [
            (400, {}, False),
            (401, {}, False),
            (402, {"code": "no_credits"}, False),
            (403, {}, False),
            (404, {}, False),
            (409, {"code": "idempotency_conflict"}, True),
            (409, {"code": "review_running"}, False),
            (410, {"code": "purged"}, False),
            (422, {}, False),
            (429, {}, True),
            (429, {"code": "review_in_flight"}, True),
            (500, {}, True),
            (502, {}, True),
            (503, {}, True),
            (503, {"code": "upstream_unavailable"}, True),
            (503, {"code": "capacity"}, True),
        ],
    )
    def test_derived_from_the_response(self, status: int, body: dict, expected: bool) -> None:
        assert map_response_to_error(status, _body(body), {}).retryable is expected

    @pytest.mark.parametrize(("status", "flag"), [(503, False), (400, True), (500, False), (422, True)])
    def test_boolean_in_failure_block_wins(self, status: int, flag: bool) -> None:
        e = map_response_to_error(status, _body({"detail": "x", "failure": {"retryable": flag}}), {})
        assert e.retryable is flag

    def test_top_level_boolean_wins_after_failure_block(self) -> None:
        assert map_response_to_error(503, _body({"retryable": False}), {}).retryable is False
        both = {"retryable": True, "failure": {"retryable": False}}
        assert map_response_to_error(400, _body(both), {}).retryable is False

    def test_non_boolean_in_failure_block_is_ignored(self) -> None:
        e = map_response_to_error(503, _body({"failure": {"retryable": "yes"}}), {})
        assert e.retryable is True

    def test_version_error_is_not_retryable(self) -> None:
        assert LenzApiVersionError(served_version="2026-10-11", expected_version="2027-02-01").retryable is False

    def test_client_side_errors(self) -> None:
        assert LenzError().retryable is None
        assert LenzPipelineError().retryable is None
        assert ReviewFailed().retryable is None
        assert CheckFailed().retryable is None
        assert LenzAuthError(message="API key required").retryable is None
        assert LenzTimeoutError().retryable is None
        assert ReviewTimeout().retryable is None
        assert CheckTimeout().retryable is None
        assert LenzWebhookSignatureError().retryable is None
        assert LenzAPIError().retryable is None
        assert LenzRateLimitError().retryable is None
        assert LenzConnectionError().retryable is True
        assert LenzRequestTimeoutError().retryable is True

    def test_value_passed_in_wins_and_is_instance_field(self) -> None:
        assert LenzPipelineError(retryable=True).retryable is True
        assert LenzAPIError(retryable=False).retryable is False
        assert LenzError(status_code=503, retryable=None).retryable is None
        e = map_response_to_error(500, b"{}", {})
        assert "retryable" in vars(e)
        e.retryable = False
        assert e.retryable is False


def test_job_error_aliases_and_exports() -> None:
    from lenz_io import errors

    for alias, original in (
        ("ReviewFailedError", "ReviewFailed"),
        ("ReviewTimeoutError", "ReviewTimeout"),
        ("CheckFailedError", "CheckFailed"),
        ("CheckTimeoutError", "CheckTimeout"),
    ):
        assert getattr(lenz_io, alias) is getattr(lenz_io, original)
        assert alias in errors.__all__ and alias in lenz_io.__all__

    for name in ("LenzNotFoundError", "LenzConnectionError", "LenzRequestTimeoutError"):
        assert name in lenz_io.__all__
        assert issubclass(getattr(lenz_io, name), LenzError)
