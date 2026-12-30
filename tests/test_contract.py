"""Strict-deserialization contract test for canonical API version 2027-02-01.

Every key in each canonical JSON fixture must map to a typed field in its SDK
Pydantic model (recursively). Any unknown key fails CI immediately.
"""

from __future__ import annotations

import dataclasses
import json
import types
import typing
from pathlib import Path

import pytest
from pydantic import BaseModel

from lenz_io.errors import (
    LenzAPIError,
    LenzGoneError,
    LenzQuotaExceededError,
    LenzRateLimitError,
    LenzUpstreamUnavailableError,
    map_response_to_error,
)
from lenz_io.models import (
    Certificate,
    Check,
    ExtractedClaims,
    FactFindingDetail,
    Finding,
    FindingStatus,
    FindingVerdict,
    Position,
    ReviewFull,
    ReviewPolicy,
    ReviewStarted,
    Usage,
    Verdict,
)
from lenz_io.webhooks import ReviewEvent

_UNION_ORIGINS: tuple[type, ...] = (typing.Union, types.UnionType)
FIXTURES = Path(__file__).parent / "fixtures" / "contract"


def _unwrap_model(annotation: typing.Any) -> type[BaseModel] | None:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin in _UNION_ORIGINS:
        for arg in args:
            if isinstance(arg, type) and issubclass(arg, BaseModel):
                return arg
    return None


def _unwrap_list_item_model(annotation: typing.Any) -> type[BaseModel] | None:
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin is list and args:
        return _unwrap_model(args[0])
    for arg in args:
        if typing.get_origin(arg) is list:
            inner = typing.get_args(arg)
            if inner:
                return _unwrap_model(inner[0])
    return None


def _check(payload: typing.Any, model_cls: type[BaseModel], path: str = "") -> list[str]:
    if not isinstance(payload, dict):
        return []
    fields = set(model_cls.model_fields.keys())
    extras = sorted(set(payload.keys()) - fields)
    errors: list[str] = []
    if extras:
        errors.append(f"{path or model_cls.__name__}: unknown server fields {extras} (model={model_cls.__name__})")
    for key, value in payload.items():
        if key not in fields:
            continue
        ann = model_cls.model_fields[key].annotation
        if isinstance(value, dict):
            nested = _unwrap_model(ann)
            if nested is not None:
                errors.extend(_check(value, nested, f"{path}.{key}" if path else key))
        elif isinstance(value, list):
            inner_cls = _unwrap_list_item_model(ann)
            if inner_cls is not None:
                for i, item in enumerate(value):
                    if isinstance(item, dict):
                        errors.extend(_check(item, inner_cls, f"{path}.{key}[{i}]" if path else f"{key}[{i}]"))
    return errors


def _load(name: str) -> dict[str, typing.Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("fixture_name", "model_cls"),
    [
        ("extract_response.json", ExtractedClaims),
        ("extract_response_no_match.json", ExtractedClaims),
        ("extract_response_located.json", ExtractedClaims),
        ("certificate.json", Certificate),
        ("usage.json", Usage),
        ("review_accepted.json", ReviewStarted),
        ("review_queued.json", ReviewFull),
        ("review_completed.json", ReviewFull),
        ("review_incomplete.json", ReviewFull),
        ("review_failed_no_claim.json", ReviewFull),
        ("review_failed_insufficient_credits.json", ReviewFull),
        ("review_failed_page_unreadable.json", ReviewFull),
        ("cancel_review_cancelled.json", ReviewFull),
        ("cancel_review_already_cancelled.json", ReviewFull),
        ("cancel_review_completed.json", ReviewFull),
        ("check_completed.json", Check),
    ],
)
def test_contract_no_unknown_fields(fixture_name: str, model_cls: type[BaseModel]) -> None:
    payload = _load(fixture_name)
    errors = _check(payload, model_cls)
    if errors:
        pytest.fail("\n".join([f"{fixture_name} -> {model_cls.__name__}:", *errors]))
    model_cls.model_validate(payload)


def test_extract_located_positions_and_language() -> None:
    payload = _load("extract_response_located.json")
    parsed = ExtractedClaims.model_validate(payload)
    assert parsed.language == "en"
    assert len(parsed.statements) == 2
    assert parsed.statements[0].positions is not None
    pos = parsed.statements[0].positions[0]
    assert isinstance(pos, Position)
    assert (pos.start, pos.end, pos.text) == (2, 12, "A rose 5%.")

    del payload["language"]
    assert ExtractedClaims.model_validate(payload).language is None


def test_review_completed_findings_and_unified_verdicts() -> None:
    parsed = ReviewFull.model_validate(_load("review_completed.json"))
    assert parsed.result == "issues_found"
    assert [f.verdict for f in parsed.findings] == [
        "Contradicted",
        "Partly contradicted",
        "Insufficient evidence",
    ]
    assert [f.triage for f in parsed.findings] == ["fix", "fix", "review"]
    assert all(f.verdict in typing.get_args(FindingVerdict) for f in parsed.findings)


@pytest.mark.parametrize("fixture_name", ["review_webhook_completed.json", "review_webhook_failed.json"])
def test_review_webhook_payload_is_fully_typed(fixture_name: str) -> None:
    payload = _load(fixture_name)
    typed = {f.name for f in dataclasses.fields(ReviewEvent)} - {"raw"}
    assert sorted(set(payload) - typed) == []
    errors = _check(payload["review"], ReviewFull, "review")
    if errors:
        pytest.fail("\n".join(errors))


def test_quota_402_envelope_maps_every_field() -> None:
    fixture = _load("error_quota_402.json")
    err = map_response_to_error(402, json.dumps(fixture), {})
    assert isinstance(err, LenzQuotaExceededError)
    assert err.message == fixture["detail"]
    assert err.code == fixture["code"]
    assert err.upgrade_url == fixture["upgrade_url"]
    assert err.remaining == fixture["remaining"]
    assert err.resets_at == fixture["resets_at"]
    assert err.credit_balance == fixture["credits_remaining"]
    assert err.cost == fixture["cost"]
    handled = {
        "detail",
        "code",
        "upgrade_url",
        "remaining",
        "credits_remaining",
        "cost",
        "resets_at",
        "requested",
        "doc_url",
    }
    assert not set(fixture) - handled


def test_rate_limit_429_envelope_maps_every_field() -> None:
    fixture = _load("error_rate_limit_429.json")
    err = map_response_to_error(429, json.dumps(fixture), {})
    assert isinstance(err, LenzRateLimitError)
    assert err.code == fixture["code"]
    assert err.limit == fixture["limit"]
    assert err.reset_in_seconds == fixture["reset_in_seconds"]
    assert err.retry_after == fixture["reset_in_seconds"]
    assert err.upgrade_url == fixture["upgrade_url"]
    handled = {"detail", "code", "limit", "reset_in_seconds", "upgrade_url", "doc_url"}
    assert not set(fixture) - handled


@pytest.mark.parametrize(
    ("fixture_name", "expected_code", "expected_retry_after"),
    [
        ("error_upstream_unavailable_503.json", "upstream_unavailable", 90),
        ("error_capacity_503.json", "capacity", 105),
    ],
)
def test_unavailable_503_envelope_maps_every_field(
    fixture_name: str, expected_code: str, expected_retry_after: int
) -> None:
    fixture = _load(fixture_name)
    err = map_response_to_error(503, json.dumps(fixture), {})
    assert isinstance(err, LenzUpstreamUnavailableError)
    assert isinstance(err, LenzAPIError)
    assert err.code == expected_code
    assert err.retry_after == expected_retry_after
    handled = {"detail", "code", "retry_after", "doc_url"}
    assert not set(fixture) - handled


def test_purged_410_envelope_maps_every_field() -> None:
    fixture = _load("error_purged_410.json")
    err = map_response_to_error(410, json.dumps(fixture), {})
    assert isinstance(err, LenzGoneError)
    assert err.code == "purged"
    assert err.purged_at == fixture["purged_at"]
    assert not set(fixture) - {"detail", "code", "purged_at"}


def test_cancel_404_extract_502_and_page_unreadable_422_envelopes() -> None:
    from lenz_io.errors import LenzNotFoundError, LenzValidationError

    f404 = _load("error_cancel_review_404.json")
    e404 = map_response_to_error(404, json.dumps(f404), {})
    assert isinstance(e404, LenzNotFoundError)
    assert e404.code == "not_found" and e404.retryable is False

    f502 = _load("error_extract_internal_502.json")
    e502 = map_response_to_error(502, json.dumps(f502), {})
    assert isinstance(e502, LenzAPIError)
    assert e502.code == "internal" and e502.retryable is False

    f422 = _load("error_extract_page_unreadable_422.json")
    e422 = map_response_to_error(422, json.dumps(f422), {})
    assert isinstance(e422, LenzValidationError)
    assert e422.code == "page_unreadable" and e422.retryable is False
    assert e422.fix == f422["hint"]


def test_unified_schema_invariants() -> None:
    assert typing.get_args(FindingStatus) == ("completed", "failed")
    assert typing.get_args(Verdict) == (
        "Supported",
        "Partly supported",
        "Partly contradicted",
        "Contradicted",
        "Insufficient evidence",
    )
    assert typing.get_args(FindingVerdict) == (
        "Supported",
        "Partly supported",
        "Partly contradicted",
        "Contradicted",
        "Insufficient evidence",
        "Not checked",
    )
    assert set(FactFindingDetail.model_fields.keys()) == {"sources", "sources_researched", "url", "coverage"}
    assert Finding().status == "completed"
    assert ReviewPolicy().max_checks is None
    assert ReviewPolicy.model_validate({"max_checks": 40}).max_checks == 40
