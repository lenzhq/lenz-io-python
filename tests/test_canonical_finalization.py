"""Tests for canonical API surface and stripped-payload resilience:

1. Top-level ``suggest_edits`` serialization on ``review*`` / ``review_file*``
   (never nested inside deprecated ``escalate``; ``escalate`` omitted unless
   deprecated escalation knobs are passed).
2. ``verifiers`` filtering on ``review()``, ``review_and_wait()``,
   ``review_file()``, and ``review_file_and_wait()``.
3. Canonical ``list_checks()``, ``delete_check()``, ``list_certificates()``,
   and ``get_certificate()``.
4. ``certificate.withdrawn`` (and top-level ``certificate_id`` / ``check_id`` /
   ``review_id`` on ``certificate.timestamped``) webhook parsing.
5. Stripped canonical payload resilience: omitting all deprecated response
   fields across ``extract()``, ``review()``, ``review_and_wait()``,
   ``list_reviews()``, ``check()``, ``check_and_wait()``, and ``usage()``.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any

import pytest
import respx
from conftest import make_client

import lenz_io
import lenz_io.models
import lenz_io.webhooks
from lenz_io import (
    Certificate,
    CertificateListPage,
    CertificateStatus,
    CertificateSummary,
    CertificateTimestamped,
    CertificateWithdrawn,
    Check,
    CheckFailed,
    CheckListPage,
    CheckSummary,
    LenzNotFoundError,
    LenzUsageError,
    LenzWebhooks,
    ReviewFailed,
    ReviewFull,
    parse_webhook,
)
from lenz_io.webhooks import SIGNATURE_HEADER, SIGNATURE_PREFIX

pytestmark = pytest.mark.usefixtures("any_client")

BASE = "https://lenz.io/api/v1"
KEY = "lenz_test_canonical_key_1234567890"


@pytest.fixture()
def client() -> Iterator[Any]:
    with make_client(api_key=KEY, max_retries=0) as c:
        yield c


def _multipart_fields(raw: bytes) -> dict[str, str]:
    """Parse non-file multipart form fields from an httpx request body."""
    text = raw.decode("utf-8", errors="replace")
    boundary = text.splitlines()[0]
    out: dict[str, str] = {}
    for part in text.split(boundary)[1:]:
        if part.startswith("--") or "\r\n\r\n" not in part:
            continue
        header_block, body = part.split("\r\n\r\n", 1)
        if 'filename="' in header_block:
            continue
        marker = 'name="'
        if marker not in header_block:
            continue
        name = header_block.split(marker, 1)[1].split('"', 1)[0]
        out[name] = body.rstrip("\r\n")
    return out


# ── 1. Top-level suggest_edits & clean escalate omission ──────────────────


class TestTopLevelSuggestEdits:
    def test_review_suggest_edits_true_is_top_level_without_escalate(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json={"review_id": "rev_se1", "status": "queued"})
            client.review("Draft text.", suggest_edits=True, idempotency_key="k1")
        body = json.loads(route.calls.last.request.content)
        assert body == {"text": "Draft text.", "suggest_edits": True, "visibility": "private"}
        assert "escalate" not in body

    def test_review_suggest_edits_with_deprecated_escalate_keeps_suggest_edits_top_level(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json={"review_id": "rev_se2", "status": "queued"})
            client.review(
                "Draft text.",
                suggest_edits=True,
                verdicts=["False"],
                max_assessments=5,
                idempotency_key="k2",
            )
        body = json.loads(route.calls.last.request.content)
        assert body["suggest_edits"] is True
        assert body["escalate"] == {"verdicts": ["False"], "max_assessments": 5}
        assert "suggest_edits" not in body["escalate"]

    def test_review_and_wait_sends_suggest_edits_top_level(self, client: Any) -> None:
        done = {
            "review_id": "rev_se3",
            "status": "completed",
            "result": "clean",
            "findings": [],
        }
        with respx.mock(base_url=BASE) as r:
            post = r.post("/review").respond(202, json={"review_id": "rev_se3", "status": "queued"})
            r.get("/reviews/rev_se3").respond(200, json=done)
            review = client.review_and_wait("Draft text.", suggest_edits=True, idempotency_key="k3")
        assert review.status == "completed"
        body = json.loads(post.calls.last.request.content)
        assert body["suggest_edits"] is True
        assert "escalate" not in body

    @pytest.mark.parametrize(("value", "expected"), [(True, "true"), (False, "false")])
    def test_review_file_suggest_edits_is_top_level_form_field_without_escalate(
        self, client: Any, value: bool, expected: str
    ) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review/file").respond(202, json={"review_id": "rev_fse", "status": "queued"})
            client.review_file(b"%PDF-1.4 fake", filename="draft.pdf", suggest_edits=value, idempotency_key="kf1")
        fields = _multipart_fields(route.calls.last.request.content)
        assert fields["suggest_edits"] == expected
        assert "escalate" not in fields

    def test_review_file_suggest_edits_none_omits_both(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review/file").respond(202, json={"review_id": "rev_fse0", "status": "queued"})
            client.review_file(b"%PDF-1.4 fake", filename="draft.pdf", idempotency_key="kf0")
        fields = _multipart_fields(route.calls.last.request.content)
        assert "suggest_edits" not in fields
        assert "escalate" not in fields

    def test_review_file_promotes_legacy_escalate_suggest_edits_and_honors_explicit_override(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review/file").respond(202, json={"review_id": "rev_fse_legacy", "status": "queued"})
            client.review_file(
                b"%PDF-1.4 fake",
                filename="draft.pdf",
                escalate={"suggest_edits": True},
                idempotency_key="kf_leg1",
            )
        fields = _multipart_fields(route.calls.last.request.content)
        assert fields["suggest_edits"] == "true"
        assert "escalate" not in fields

        with respx.mock(base_url=BASE) as r:
            route = r.post("/review/file").respond(202, json={"review_id": "rev_fse_override", "status": "queued"})
            client.review_file(
                b"%PDF-1.4 fake",
                filename="draft.pdf",
                escalate={"suggest_edits": True, "verdicts": ["False"]},
                suggest_edits=False,
                idempotency_key="kf_leg2",
            )
        fields = _multipart_fields(route.calls.last.request.content)
        assert fields["suggest_edits"] == "false"
        assert json.loads(fields["escalate"]) == {"verdicts": ["False"]}

    def test_review_file_and_wait_sends_suggest_edits_top_level(self, client: Any) -> None:
        done = {
            "review_id": "rev_fsew",
            "status": "completed",
            "result": "clean",
            "findings": [],
        }
        with respx.mock(base_url=BASE) as r:
            post = r.post("/review/file").respond(202, json={"review_id": "rev_fsew", "status": "queued"})
            r.get("/reviews/rev_fsew").respond(200, json=done)
            review = client.review_file_and_wait(
                b"%PDF-1.4 fake", filename="draft.pdf", suggest_edits=True, idempotency_key="kfw"
            )
        assert review.status == "completed"
        fields = _multipart_fields(post.calls.last.request.content)
        assert fields["suggest_edits"] == "true"
        assert "escalate" not in fields


# ── 2. verifiers parameter on review* & review_file* ──────────────────────


class TestReviewVerifiers:
    def test_review_sends_verifiers_and_deduplicates_in_order(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json={"review_id": "rev_v1", "status": "queued"})
            client.review("Draft.", verifiers=["citation", "fact", "citation"], idempotency_key="kv1")
        body = json.loads(route.calls.last.request.content)
        assert body["verifiers"] == ["citation", "fact"]
        assert "escalate" not in body

    def test_review_accepts_all_six_verifiers_as_tuple(self, client: Any) -> None:
        all_six = ("fact", "citation", "math", "visual", "logic", "reference")
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json={"review_id": "rev_v6", "status": "queued"})
            client.review("Draft.", verifiers=all_six, idempotency_key="kv6")
        body = json.loads(route.calls.last.request.content)
        assert body["verifiers"] == list(all_six)

    def test_review_accepts_reference_verifier_alone(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json={"review_id": "rev_vref", "status": "queued"})
            client.review("Draft.", verifiers=["reference"], idempotency_key="kvref")
        body = json.loads(route.calls.last.request.content)
        assert body["verifiers"] == ["reference"]

    def test_review_and_wait_forwards_verifiers(self, client: Any) -> None:
        done = {"review_id": "rev_vw", "status": "completed", "result": "clean", "findings": []}
        with respx.mock(base_url=BASE) as r:
            post = r.post("/review").respond(202, json={"review_id": "rev_vw", "status": "queued"})
            r.get("/reviews/rev_vw").respond(200, json=done)
            client.review_and_wait("Draft.", verifiers=["fact", "math"], idempotency_key="kvw")
        assert json.loads(post.calls.last.request.content)["verifiers"] == ["fact", "math"]

    def test_review_file_sends_verifiers_as_json_array_string(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review/file").respond(202, json={"review_id": "rev_fv", "status": "queued"})
            client.review_file(
                b"%PDF-1.4 fake",
                filename="report.pdf",
                verifiers=["fact", "visual", "logic", "reference"],
                idempotency_key="kfv",
            )
        fields = _multipart_fields(route.calls.last.request.content)
        assert json.loads(fields["verifiers"]) == ["fact", "visual", "logic", "reference"]
        assert "escalate" not in fields

    def test_review_file_accepts_reference_verifier_alone(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review/file").respond(202, json={"review_id": "rev_fvref", "status": "queued"})
            client.review_file(
                b"%PDF-1.4 fake",
                filename="report.pdf",
                verifiers=["reference"],
                idempotency_key="kfvref",
            )
        fields = _multipart_fields(route.calls.last.request.content)
        assert json.loads(fields["verifiers"]) == ["reference"]

    def test_review_file_and_wait_forwards_verifiers(self, client: Any) -> None:
        done = {"review_id": "rev_fvw", "status": "completed", "result": "clean", "findings": []}
        with respx.mock(base_url=BASE) as r:
            post = r.post("/review/file").respond(202, json={"review_id": "rev_fvw", "status": "queued"})
            r.get("/reviews/rev_fvw").respond(200, json=done)
            client.review_file_and_wait(
                b"%PDF-1.4 fake",
                filename="report.pdf",
                verifiers=["citation"],
                idempotency_key="kfvw",
            )
        fields = _multipart_fields(post.calls.last.request.content)
        assert json.loads(fields["verifiers"]) == ["citation"]

    @pytest.mark.parametrize(
        ("bad", "code"),
        [
            ([], "empty_list"),
            ("fact", "invalid_argument"),
            (b"fact", "invalid_argument"),
            ({"fact"}, "invalid_argument"),
            (["fact", "bogus"], "invalid_argument"),
            ([123], "invalid_argument"),
        ],
    )
    def test_review_rejects_invalid_verifiers_before_request(self, client: Any, bad: Any, code: str) -> None:
        with respx.mock(base_url=BASE) as r:
            with pytest.raises(LenzUsageError) as exc:
                client.review("Draft.", verifiers=bad)
            assert exc.value.code == code
            assert exc.value.param == "verifiers"
            assert not r.calls

    def test_review_file_validates_verifiers_before_consuming_stream(self, client: Any) -> None:
        class _TrackingStream(io.BytesIO):
            read_called = False

            def read(self, *args: Any, **kwargs: Any) -> bytes:
                self.read_called = True
                return super().read(*args, **kwargs)

        stream = _TrackingStream(b"%PDF-1.4 fake")
        with pytest.raises(LenzUsageError) as exc:
            client.review_file(stream, filename="draft.pdf", verifiers=["unknown"])
        assert exc.value.param == "verifiers"
        assert stream.read_called is False


# ── 3. Canonical list_checks, delete_check, list_certificates, get_certificate ──


class TestChecksHistoryAndDelete:
    def test_list_checks_defaults_and_parsing(self, client: Any) -> None:
        payload = {
            "items": [
                {
                    "check_id": "chk_001",
                    "verifier": "fact",
                    "status": "completed",
                    "result": "issues_found",
                    "review_id": "rev_parent",
                    "created_at": "2026-12-15T10:00:00Z",
                    "completed_at": "2026-12-15T10:00:12Z",
                    "language": "en",
                    "stats": {
                        "triage": {"fix": 1, "review": 0, "ok": 0, "not_checked": 0},
                        "completed": 1,
                        "failed": 0,
                        "unchecked": 0,
                        "sources": 3,
                        "domains": 2,
                    },
                    "credits": {"charged": 1},
                    "failure": None,
                    "purged": False,
                }
            ],
            "total": 1,
            "page": 1,
            "page_size": 20,
        }
        with respx.mock(base_url=BASE) as r:
            route = r.get("/checks").respond(200, json=payload, headers={"X-Request-ID": "req_lc"})
            out = client.list_checks()
        assert isinstance(out, CheckListPage)
        assert out.http_status == 200
        assert out.headers["x-request-id"] == "req_lc"
        assert out.total == 1
        assert out.page == 1
        assert out.page_size == 20
        assert len(out.items) == 1
        item = out.items[0]
        assert isinstance(item, CheckSummary)
        assert item.check_id == "chk_001"
        assert item.verifier == "fact"
        assert item.status == "completed"
        assert item.result == "issues_found"
        assert item.review_id == "rev_parent"
        assert item.stats is not None
        assert item.stats.completed == 1
        assert item.stats.triage is not None and item.stats.triage.fix == 1
        assert item.credits.charged == 1
        assert item.purged is False
        assert dict(route.calls.last.request.url.params) == {"page": "1", "page_size": "20"}

    def test_list_checks_filters(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.get("/checks").respond(200, json={"items": [], "total": 0, "page": 2, "page_size": 50})
            out = client.list_checks(
                page=2,
                page_size=50,
                verifier="citation",
                review_id="rev_9",
                status="completed",
                created_after="2026-12-01T00:00:00Z",
            )
        assert out.page == 2
        assert dict(route.calls.last.request.url.params) == {
            "page": "2",
            "page_size": "50",
            "verifier": "citation",
            "review_id": "rev_9",
            "status": "completed",
            "created_after": "2026-12-01T00:00:00Z",
        }

    def test_list_checks_omits_page_size_when_none_and_accepts_datetime(self, client: Any) -> None:
        dt = datetime(2026, 12, 1, 12, 30, 0, tzinfo=timezone.utc)
        with respx.mock(base_url=BASE) as r:
            route = r.get("/checks").respond(200, json={"items": [], "total": 0, "page": 1, "page_size": 20})
            client.list_checks(page_size=None, created_after=dt)
        assert dict(route.calls.last.request.url.params) == {
            "page": "1",
            "created_after": "2026-12-01T12:30:00+00:00",
        }

    @pytest.mark.parametrize(
        ("kwargs", "param"),
        [
            ({"page": 0}, "page"),
            ({"page": True}, "page"),
            ({"page_size": 0}, "page_size"),
            ({"page_size": 101}, "page_size"),
            ({"page_size": False}, "page_size"),
            ({"verifier": ""}, "verifier"),
            ({"review_id": "   "}, "review_id"),
            ({"status": ""}, "status"),
            ({"created_after": ""}, "created_after"),
        ],
    )
    def test_list_checks_rejects_invalid_params(self, client: Any, kwargs: dict[str, Any], param: str) -> None:
        with pytest.raises(LenzUsageError) as exc:
            client.list_checks(**kwargs)
        assert exc.value.param == param

    def test_delete_check_200_and_404_idempotent(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            r_ok = r.delete("/checks/chk_1").respond(200, json={"ok": True})
            r_gone_no_hdr = r.delete("/checks/chk_gone").respond(404, json={"detail": "Check not found."})
            r_gone_canonical = r.delete("/checks/chk_gone_v").respond(
                404,
                json={"detail": "Check not found."},
                headers={"X-Lenz-API-Version": "2026-10-11"},
            )
            assert client.delete_check("chk_1") is True
            assert client.delete_check("chk_gone") is True
            assert client.delete_check("chk_gone_v") is True
        assert r_ok.call_count == 1 and r_ok.calls.last.request.content == b""
        assert r_gone_no_hdr.call_count == 1
        assert r_gone_canonical.call_count == 1

    def test_delete_check_404_wrong_api_version_still_raises(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            r.delete("/checks/chk_old").respond(
                404,
                json={"detail": "Not found."},
                headers={"X-Lenz-API-Version": "2026-05-13"},
            )
            with pytest.raises(LenzNotFoundError):
                client.delete_check("chk_old")

    def test_delete_check_rejects_blank_id(self, client: Any) -> None:
        with pytest.raises(LenzUsageError) as exc:
            client.delete_check("")
        assert exc.value.param == "check_id"


class TestCertificatesMethods:
    def test_list_certificates_defaults_and_parsing(self, client: Any) -> None:
        payload = {
            "items": [
                {
                    "certificate_id": "cert_abc123",
                    "certificate_url": "https://lenz.io/certificate/cert_abc123",
                    "status": "covered",
                    "statement": "The Eiffel Tower is in Paris.",
                    "verdict": "Accurate",
                    "as_of": "2026-12-15T10:00:00Z",
                    "issued_at": "2026-12-15T10:00:05Z",
                    "timestamped_at": "2026-12-15T10:01:00Z",
                    "withdrawn_at": None,
                    "review_id": "rev_1",
                    "check_id": "chk_1",
                    "currency": "EUR",
                    "cap": 10000,
                    "aggregate": 500000,
                    "terms_version": "v1",
                }
            ],
            "total": 1,
            "page": 1,
            "page_size": 20,
        }
        with respx.mock(base_url=BASE) as r:
            route = r.get("/certificates").respond(200, json=payload, headers={"X-Request-ID": "req_certs"})
            out = client.list_certificates()
        assert isinstance(out, CertificateListPage)
        assert out.http_status == 200
        assert out.headers["x-request-id"] == "req_certs"
        assert out.total == 1
        assert len(out.items) == 1
        cert = out.items[0]
        assert isinstance(cert, CertificateSummary)
        assert cert.certificate_id == "cert_abc123"
        assert cert.status == "covered"
        assert cert.verdict == "Accurate"
        assert cert.review_id == "rev_1"
        assert cert.check_id == "chk_1"
        assert cert.timestamped_at == "2026-12-15T10:01:00Z"
        assert cert.withdrawn_at is None
        assert cert.cap == 10000
        assert cert.aggregate == 500000
        assert dict(route.calls.last.request.url.params) == {"page": "1", "page_size": "20"}

    def test_list_certificates_filters(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.get("/certificates").respond(200, json={"items": [], "total": 0, "page": 3, "page_size": 10})
            out = client.list_certificates(
                page=3,
                page_size=10,
                status="withdrawn",
                review_id="rev_1",
                check_id="chk_2",
                created_after="2026-12-01T00:00:00Z",
            )
        assert out.page == 3
        assert dict(route.calls.last.request.url.params) == {
            "page": "3",
            "page_size": "10",
            "status": "withdrawn",
            "review_id": "rev_1",
            "check_id": "chk_2",
            "created_after": "2026-12-01T00:00:00Z",
        }

    def test_list_certificates_omits_page_size_when_none_and_accepts_datetime(self, client: Any) -> None:
        dt = datetime(2026, 12, 5, 8, 0, 0, tzinfo=timezone.utc)
        with respx.mock(base_url=BASE) as r:
            route = r.get("/certificates").respond(200, json={"items": [], "total": 0, "page": 1, "page_size": 20})
            client.list_certificates(page_size=None, created_after=dt)
        assert dict(route.calls.last.request.url.params) == {
            "page": "1",
            "created_after": "2026-12-05T08:00:00+00:00",
        }

    @pytest.mark.parametrize(
        ("kwargs", "param"),
        [
            ({"page": 0}, "page"),
            ({"page_size": 101}, "page_size"),
            ({"status": ""}, "status"),
            ({"review_id": ""}, "review_id"),
            ({"check_id": "  "}, "check_id"),
            ({"created_after": ""}, "created_after"),
        ],
    )
    def test_list_certificates_rejects_invalid_params(self, client: Any, kwargs: dict[str, Any], param: str) -> None:
        with pytest.raises(LenzUsageError) as exc:
            client.list_certificates(**kwargs)
        assert exc.value.param == param

    def test_get_certificate_returns_signed_document(self, client: Any) -> None:
        doc = {
            "document_version": 1,
            "certificate_id": "cert_abc123",
            "record_version": "1",
            "payload": {"atomic_claim": "The Eiffel Tower is in Paris.", "verdict": "True", "cap": 10000},
            "leaf": "a" * 64,
            "signature": "MEUCIQ...",
            "key_id": "projects/lenz/locations/eu/keyRings/coverage/cryptoKeys/cert/cryptoKeyVersions/1",
            "anchors": {"rfc3161": {"authority": "qtsp", "timestamped_at": "2026-12-15T10:01:00Z"}},
            "withdrawn_at": None,
            "keys_url": "https://lenz.io/.well-known/lenz-certificate-keys.json",
            "verifier_url": "https://lenz.io/verify_certificate.py",
        }
        with respx.mock(base_url=BASE) as r:
            route = r.get("/certificates/cert_abc123").respond(200, json=doc)
            cert = client.get_certificate("cert_abc123")
        assert isinstance(cert, Certificate)
        assert cert.http_status == 200
        assert cert.certificate_id == "cert_abc123"
        assert cert.leaf == "a" * 64
        assert cert.signature == "MEUCIQ..."
        assert cert.raw == doc
        assert "Authorization" in route.calls.last.request.headers

    def test_get_certificate_404_raises(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            r.get("/certificates/missing").respond(404, json={"detail": "Certificate not found."})
            with pytest.raises(LenzNotFoundError):
                client.get_certificate("missing")

    def test_get_certificate_rejects_blank_id(self, client: Any) -> None:
        with pytest.raises(LenzUsageError) as exc:
            client.get_certificate("")
        assert exc.value.param == "certificate_id"

    @pytest.mark.sync_only
    def test_new_models_and_webhooks_are_exported(self) -> None:
        for name in (
            "CertificateListPage",
            "CertificateStatus",
            "CertificateSummary",
            "CheckListPage",
            "CheckSummary",
        ):
            assert name in lenz_io.__all__
            assert name in lenz_io.models.__all__
            assert getattr(lenz_io, name) is getattr(lenz_io.models, name)
        for name in ("CertificateTimestamped", "CertificateWithdrawn"):
            assert name in lenz_io.__all__
            assert name in lenz_io.webhooks.__all__
            assert getattr(lenz_io, name) is getattr(lenz_io.webhooks, name)
        assert CertificateStatus is not None


# ── 4. certificate.withdrawn & certificate.timestamped webhooks ───────────


@pytest.mark.sync_only
class TestCertificateWebhooks:
    def _sign(self, body: bytes, secret: str) -> str:
        mac = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        return f"{SIGNATURE_PREFIX}{mac}"

    def test_certificate_withdrawn_parses_top_level_ids_and_coverage(self) -> None:
        secret = "whsec_test_123"
        payload = {
            "event": "certificate.withdrawn",
            "event_id": "evt_w1",
            "task_id": "t_w1",
            "verification_id": "v_w1",
            "review_id": "rev_w1",
            "check_id": "chk_w1",
            "certificate_id": "cert_w1",
            "status": "withdrawn",
            "attempt": 1,
            "delivered_at": datetime.now(timezone.utc).isoformat(),
            "coverage": {
                "status": "uncovered",
                "reasons": ["withdrawn"],
                "certificate_id": "cert_w1",
                "certificate_url": "https://lenz.io/certificate/cert_w1",
            },
        }
        raw_body = json.dumps(payload).encode("utf-8")
        wh = LenzWebhooks(secret=secret)
        event = wh.parse(raw_body, {SIGNATURE_HEADER: self._sign(raw_body, secret)})
        assert isinstance(event, CertificateWithdrawn)
        assert event.event == "certificate.withdrawn"
        assert event.event_id == "evt_w1"
        assert event.status == "withdrawn"
        assert event.certificate_id == "cert_w1"
        assert event.check_id == "chk_w1"
        assert event.review_id == "rev_w1"
        assert event.verification_id == "v_w1"
        assert event.coverage["reasons"] == ["withdrawn"]

    def test_certificate_withdrawn_falls_back_to_coverage_cert_id_and_handles_missing_fields(self) -> None:
        event = parse_webhook(
            {
                "event": "certificate.withdrawn",
                "status": "withdrawn",
                "coverage": {"status": "uncovered", "reasons": ["withdrawn"], "certificate_id": "cert_nested"},
            }
        )
        assert isinstance(event, CertificateWithdrawn)
        assert event.certificate_id == "cert_nested"
        assert event.check_id is None
        assert event.review_id is None
        assert event.task_id == ""

        empty = parse_webhook({"event": "certificate.withdrawn", "status": "withdrawn", "coverage": None})
        assert isinstance(empty, CertificateWithdrawn)
        assert empty.coverage == {}
        assert empty.certificate_id is None

    def test_certificate_timestamped_exposes_top_level_certificate_check_review_ids(self) -> None:
        event = parse_webhook(
            {
                "event": "certificate.timestamped",
                "event_id": "evt_t1",
                "task_id": "t_t1",
                "certificate_id": "cert_t1",
                "check_id": "chk_t1",
                "review_id": "rev_t1",
                "status": "completed",
                "coverage": {"status": "covered", "certificate_id": "cert_t1"},
            }
        )
        assert isinstance(event, CertificateTimestamped)
        assert event.certificate_id == "cert_t1"
        assert event.check_id == "chk_t1"
        assert event.review_id == "rev_t1"

        # Legacy payload without top-level certificate_id falls back to coverage
        legacy = parse_webhook(
            {
                "event": "certificate.timestamped",
                "task_id": "t_legacy",
                "status": "completed",
                "coverage": {"status": "covered", "certificate_id": "cert_from_cov"},
            }
        )
        assert isinstance(legacy, CertificateTimestamped)
        assert legacy.certificate_id == "cert_from_cov"
        assert legacy.check_id is None
        assert legacy.review_id is None


# ── 5. Stripped canonical payload resilience ──────────────────────────────


_STRIPPED_REVIEW_RUNNING = {
    "review_id": "rev_strip",
    "view": "full",
    "status": "running",
    "result": None,
    "created_at": "2026-12-15T10:00:00Z",
    "completed_at": None,
    "language": "en",
    "poll_after_seconds": 5,
    "progress": {"message": "Checking statements", "completed": 1, "total": 2},
    "stats": {
        "triage": {"fix": 0, "review": 0, "ok": 1, "not_checked": 0},
        "completed": 1,
        "failed": 0,
        "unchecked": 0,
    },
    "credits": {"charged": 1},
    "findings": [],
    "warnings": [],
    "unchecked": [],
}

_STRIPPED_REVIEW_DONE = {
    "review_id": "rev_strip",
    "view": "full",
    "status": "completed",
    "result": "issues_found",
    "created_at": "2026-12-15T10:00:00Z",
    "completed_at": "2026-12-15T10:01:00Z",
    "language": "en",
    "poll_after_seconds": None,
    "progress": None,
    "stats": {
        "triage": {"fix": 1, "review": 0, "ok": 1, "not_checked": 0},
        "completed": 2,
        "failed": 0,
        "unchecked": 1,
        "sources": 4,
        "domains": 3,
    },
    "credits": {"charged": 2},
    "findings": [
        {
            "index": 0,
            "review_index": 0,
            "verifier": "fact",
            "status": "completed",
            "triage": "fix",
            "statement": "The Eiffel Tower is in Berlin.",
            "positions": [{"start": 0, "end": 30, "text": "The Eiffel Tower is in Berlin."}],
            "verdict": "Inaccurate",
            "confidence": "high",
            "rationale": "The Eiffel Tower is in Paris.",
            "suggestion": {
                "rewrite": "The Eiffel Tower is in Paris.",
                "edits": [{"start": 23, "end": 29, "text": "Berlin", "replacement": "Paris"}],
            },
            "fact": {
                "sources": [{"url": "https://example.org", "title": "Eiffel Tower"}],
                "sources_researched": 4,
                "url": "https://lenz.io/c/eiffel-tower",
            },
        },
        {
            "index": 1,
            "review_index": 0,
            "verifier": "citation",
            "status": "completed",
            "triage": "ok",
            "statement": "See https://example.org.",
            "verdict": "Supported",
            "rationale": "The cited page supports the statement.",
            "citation": {
                "cited": {"url": "https://example.org"},
                "source": {"url": "https://example.org", "title": "Example"},
            },
        },
    ],
    "unchecked": [
        {"verifier": "fact", "index": 2, "statement": "Extra unchecked statement.", "positions": []},
    ],
    "warnings": [],
}

_STRIPPED_CHECK_DONE = {
    "check_id": "chk_strip",
    "verifier": "fact",
    "status": "completed",
    "result": "issues_found",
    "created_at": "2026-12-15T10:00:00Z",
    "completed_at": "2026-12-15T10:00:08Z",
    "language": "en",
    "poll_after_seconds": None,
    "progress": None,
    "stats": {
        "triage": {"fix": 1, "review": 0, "ok": 0, "not_checked": 0},
        "completed": 1,
        "failed": 0,
        "unchecked": 0,
        "sources": 2,
        "domains": 2,
    },
    "credits": {"charged": 1},
    "findings": [
        {
            "index": 0,
            "review_index": 0,
            "verifier": "fact",
            "status": "completed",
            "triage": "fix",
            "statement": "The Moon is made of cheese.",
            "verdict": "Inaccurate",
            "confidence": "high",
            "rationale": "The Moon is composed primarily of silicate rock and metal.",
            "fact": {"sources": [], "sources_researched": 2},
        }
    ],
    "warnings": [],
}


class TestCanonicalPayloadResilience:
    @pytest.mark.parametrize("legacy_aliases", [True, False])
    def test_extract_handles_stripped_canonical_payload(self, legacy_aliases: bool) -> None:
        stripped = {
            "status": "ready",
            "statements": [
                {
                    "statement": "Earth orbits the Sun.",
                    "positions": [{"start": 0, "end": 21, "text": "Earth orbits the Sun."}],
                }
            ],
            "language": "en",
        }
        with make_client(api_key=KEY, max_retries=0, legacy_aliases=legacy_aliases) as c:
            with respx.mock(base_url=BASE) as r:
                r.post("/extract").respond(200, json=stripped)
                out = c.extract(text="Earth orbits the Sun.", locate=True)
        assert out.status == "ready"
        assert len(out.statements) == 1
        assert out.statements[0].statement == "Earth orbits the Sun."
        assert out.statements[0].positions is not None
        assert out.statements[0].positions[0].start == 0
        assert out.raw == stripped

    @pytest.mark.parametrize("legacy_aliases", [True, False])
    def test_review_and_wait_handles_stripped_canonical_payloads(
        self, monkeypatch: pytest.MonkeyPatch, legacy_aliases: bool
    ) -> None:
        import lenz_io.async_client as async_mod
        import lenz_io.client as sync_mod

        monkeypatch.setattr(sync_mod.time, "sleep", lambda _s: None)

        async def _no_sleep(_s: float) -> None:
            return None

        monkeypatch.setattr(async_mod, "_sleep", _no_sleep)

        updates: list[str] = []
        with make_client(api_key=KEY, max_retries=0, legacy_aliases=legacy_aliases) as c:
            with respx.mock(base_url=BASE) as r:
                r.post("/review").respond(202, json={"review_id": "rev_strip", "status": "queued"})
                r.get("/reviews/rev_strip").mock(
                    side_effect=[
                        respx.MockResponse(200, json=_STRIPPED_REVIEW_RUNNING),
                        respx.MockResponse(200, json=_STRIPPED_REVIEW_DONE),
                    ]
                )
                review = c.review_and_wait(
                    "The Eiffel Tower is in Berlin. See https://example.org.",
                    on_update=lambda rev: updates.append(rev.status),
                    idempotency_key="k_strip",
                )
        assert isinstance(review, ReviewFull)
        assert updates == ["running", "completed"]
        assert review.result == "issues_found"
        assert review.outcome is None
        assert review.stats is not None
        assert review.stats.completed == 2
        assert review.stats.triage is not None and review.stats.triage.fix == 1
        assert len(review.findings) == 2
        assert review.findings[0].triage == "fix"
        assert review.findings[0].flagged is True
        assert review.findings[1].triage == "ok"
        assert review.findings[1].flagged is False
        assert review.unchecked is not None and len(review.unchecked) == 1
        assert review.claims == []
        assert review.issues == []

    def test_review_and_wait_failed_stripped_canonical_payload(self, client: Any) -> None:
        failed = {
            "review_id": "rev_fail",
            "view": "full",
            "status": "failed",
            "result": "unchecked",
            "findings": [],
            "warnings": [],
            "failure": {
                "code": "page_unreadable",
                "detail": "Could not read URL.",
                "failure_class": "invalid_input",
                "retryable": False,
                "hint": "Paste the text directly.",
            },
        }
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json={"review_id": "rev_fail", "status": "queued"})
            r.get("/reviews/rev_fail").respond(200, json=failed)
            with pytest.raises(ReviewFailed) as exc:
                client.review_and_wait("https://example.invalid/doc", idempotency_key="kf_strip")
        assert exc.value.failure_class == "invalid_input"
        assert exc.value.failure_reason == "page_unreadable"

    def test_list_reviews_handles_stripped_canonical_payload(self, client: Any) -> None:
        page = {
            "items": [
                {
                    "review_id": "rev_strip",
                    "status": "completed",
                    "result": "clean",
                    "created_at": "2026-12-15T10:00:00Z",
                    "completed_at": "2026-12-15T10:00:30Z",
                    "language": "en",
                    "stats": {
                        "triage": {"fix": 0, "review": 0, "ok": 2, "not_checked": 0},
                        "completed": 2,
                        "failed": 0,
                        "unchecked": 0,
                    },
                    "credits": {"charged": 2},
                }
            ],
            "total": 1,
            "page": 1,
            "page_size": 20,
        }
        with respx.mock(base_url=BASE) as r:
            r.get("/reviews").respond(200, json=page)
            out = client.list_reviews()
        assert out.items[0].result == "clean"
        assert out.items[0].outcome is None
        assert out.items[0].stats is not None and out.items[0].stats.completed == 2

    @pytest.mark.parametrize("legacy_aliases", [True, False])
    def test_check_and_check_and_wait_handle_stripped_canonical_payloads(
        self, monkeypatch: pytest.MonkeyPatch, legacy_aliases: bool
    ) -> None:
        import lenz_io.async_client as async_mod
        import lenz_io.client as sync_mod

        monkeypatch.setattr(sync_mod.time, "sleep", lambda _s: None)

        async def _no_sleep(_s: float) -> None:
            return None

        monkeypatch.setattr(async_mod, "_sleep", _no_sleep)

        running = {
            "check_id": "chk_strip",
            "verifier": "fact",
            "status": "running",
            "result": None,
            "poll_after_seconds": 5,
            "progress": {"message": "Researching", "completed": 0, "total": 1},
            "findings": [],
            "warnings": [],
        }
        with make_client(api_key=KEY, max_retries=0, legacy_aliases=legacy_aliases) as c:
            with respx.mock(base_url=BASE) as r:
                # Synchronous 200 check()
                r.post("/check").respond(200, json=_STRIPPED_CHECK_DONE)
                sync_res = c.check("The Moon is made of cheese.", idempotency_key="kc1")
            assert isinstance(sync_res, Check)
            assert sync_res.result == "issues_found"
            assert sync_res.outcome is None
            assert sync_res.findings[0].flagged is True
            assert sync_res.stats is not None and sync_res.stats.completed == 1

            with respx.mock(base_url=BASE) as r:
                # Async 202 -> poll -> completed check_and_wait()
                r.post("/check").respond(202, json={"check_id": "chk_strip", "status": "queued", "findings": []})
                r.get("/checks/chk_strip").mock(
                    side_effect=[
                        respx.MockResponse(200, json=running),
                        respx.MockResponse(200, json=_STRIPPED_CHECK_DONE),
                    ]
                )
                waited = c.check_and_wait("The Moon is made of cheese.", idempotency_key="kc2")
            assert waited.status == "completed"
            assert waited.result == "issues_found"
            assert waited.findings[0].triage == "fix"
            assert waited.findings[0].flagged is True

    def test_check_and_wait_failed_stripped_canonical_payload(self, client: Any) -> None:
        failed = {
            "check_id": "chk_fail",
            "verifier": "fact",
            "status": "failed",
            "result": "unchecked",
            "findings": [],
            "warnings": [],
            "failure": {
                "code": "upstream_unavailable",
                "detail": "Upstream model unavailable.",
                "failure_class": "upstream_unavailable",
                "retryable": True,
            },
        }
        with respx.mock(base_url=BASE) as r:
            r.post("/check").respond(202, json={"check_id": "chk_fail", "status": "queued", "findings": []})
            r.get("/checks/chk_fail").respond(200, json=failed)
            with pytest.raises(CheckFailed) as exc:
                client.check_and_wait("A claim.", idempotency_key="kcf")
        assert exc.value.failure_class == "upstream_unavailable"
        assert exc.value.retryable is True

    def test_usage_handles_stripped_canonical_payload_without_cost_options(self, client: Any) -> None:
        stripped_usage = {
            "tier": "pro",
            "checks": {"remaining": 450, "limit": 500, "resets_at": "2027-01-01T00:00:00Z"},
            "costs": {"fact": 1, "citation": 1, "math": 1, "visual": 1, "logic": 1, "extract": 1},
        }
        with respx.mock(base_url=BASE) as r:
            r.get("/me/usage").respond(200, json=stripped_usage)
            out = client.usage()
        assert out.tier == "pro"
        assert out.cost_options == {}

    def test_list_checks_and_certificates_tolerate_purged_and_null_fields(self, client: Any) -> None:
        checks_payload = {
            "items": [
                {
                    "check_id": "chk_purged",
                    "verifier": None,
                    "status": "completed",
                    "outcome": "clean",
                    "created_at": None,
                    "language": None,
                    "credits": None,
                    "purged": True,
                }
            ],
            "total": 1,
            "page": 1,
            "page_size": 20,
        }
        certs_payload = {
            "items": [
                {
                    "certificate_id": "cert_purged",
                    "certificate_url": "https://lenz.io/certificate/cert_purged",
                    "status": "withdrawn",
                    "statement": None,
                    "verdict": None,
                    "as_of": None,
                    "issued_at": None,
                    "withdrawn_at": "2026-12-15T11:00:00Z",
                    "currency": None,
                    "cap": None,
                    "aggregate": None,
                    "terms_version": None,
                }
            ],
            "total": 1,
            "page": 1,
            "page_size": 20,
        }
        with respx.mock(base_url=BASE) as r:
            r.get("/checks").respond(200, json=checks_payload)
            r.get("/certificates").respond(200, json=certs_payload)
            r.get("/certificates/cert_purged").respond(
                200,
                json={"certificate_id": "cert_purged", "leaf": "b" * 64, "withdrawn_at": "2026-12-15T11:00:00Z"},
            )
            checks_page = client.list_checks()
            certs_page = client.list_certificates()
            cert_doc = client.get_certificate("cert_purged")
        assert checks_page.items[0].result == "clean"
        assert checks_page.items[0].credits.charged == 0
        assert checks_page.items[0].purged is True
        assert certs_page.items[0].statement == ""
        assert certs_page.items[0].cap == 0
        assert certs_page.items[0].withdrawn_at == "2026-12-15T11:00:00Z"
        assert cert_doc.withdrawn_at == "2026-12-15T11:00:00Z"


# ── 6. check() / check_and_wait() suggest_edits & list_reviews() filters ──


class TestCheckSuggestEditsAndListReviewsFilters:
    def test_check_suggest_edits_canonical_wire_and_alias(self, client: Any) -> None:
        done = {"check_id": "chk_se", "verifier": "fact", "status": "completed", "result": "clean", "findings": []}
        with respx.mock(base_url=BASE) as r:
            route = r.post("/check").respond(200, json=done)

            client.check("A.", suggest_edits=True, idempotency_key="k1")
            body1 = json.loads(route.calls.last.request.content)
            assert body1["suggest_edits"] is True
            assert "suggest_rewrite" not in body1

            # Backward-compatible alias still maps to canonical suggest_edits on the wire
            client.check("A.", suggest_rewrite=True, idempotency_key="k2")
            body2 = json.loads(route.calls.last.request.content)
            assert body2["suggest_edits"] is True
            assert "suggest_rewrite" not in body2

            # Agreeing booleans succeed cleanly
            client.check("A.", suggest_edits=True, suggest_rewrite=True, idempotency_key="k3")
            body3 = json.loads(route.calls.last.request.content)
            assert body3["suggest_edits"] is True
            assert "suggest_rewrite" not in body3

            # Explicit False is preserved on the wire (e.g. opting out on review_id-linked checks)
            client.check("A.", suggest_edits=False, suggest_rewrite=False, idempotency_key="k4")
            body4 = json.loads(route.calls.last.request.content)
            assert body4["suggest_edits"] is False
            assert "suggest_rewrite" not in body4

            client.check("A.", review_id="rev_1", suggest_edits=False, idempotency_key="k5")
            body5 = json.loads(route.calls.last.request.content)
            assert body5["review_id"] == "rev_1"
            assert body5["suggest_edits"] is False

            # Omitted (None) omits the key so review_id checks inherit parent review policy
            client.check("A.", review_id="rev_1", idempotency_key="k6")
            body6 = json.loads(route.calls.last.request.content)
            assert "suggest_edits" not in body6
            assert "suggest_rewrite" not in body6

    def test_check_and_wait_forwards_suggest_edits_and_alias(self, client: Any) -> None:
        done = {"check_id": "chk_sew", "verifier": "fact", "status": "completed", "result": "clean", "findings": []}
        with respx.mock(base_url=BASE) as r:
            route = r.post("/check").respond(200, json=done)
            client.check_and_wait("A.", suggest_edits=True, idempotency_key="kw1")
            assert json.loads(route.calls.last.request.content)["suggest_edits"] is True
            assert "suggest_rewrite" not in json.loads(route.calls.last.request.content)

            client.check_and_wait("A.", suggest_rewrite=True, idempotency_key="kw2")
            assert json.loads(route.calls.last.request.content)["suggest_edits"] is True
            assert "suggest_rewrite" not in json.loads(route.calls.last.request.content)

    @pytest.mark.parametrize(
        ("se", "sr"),
        [(True, False), (False, True)],
    )
    def test_check_conflicting_suggest_edits_and_suggest_rewrite_raises_value_error(
        self, client: Any, se: bool, sr: bool
    ) -> None:
        with respx.mock(base_url=BASE) as r:
            with pytest.raises(ValueError) as exc:
                client.check("A.", suggest_edits=se, suggest_rewrite=sr)
            assert isinstance(exc.value, LenzUsageError)
            assert exc.value.code == "conflicting_input"
            assert exc.value.param == "suggest_rewrite"
            with pytest.raises(ValueError) as exc_wait:
                client.check_and_wait("A.", suggest_edits=se, suggest_rewrite=sr)
            assert isinstance(exc_wait.value, LenzUsageError)
            assert exc_wait.value.code == "conflicting_input"
            assert exc_wait.value.param == "suggest_rewrite"
            assert not r.calls

    @pytest.mark.parametrize(
        ("kwargs", "param"),
        [({"suggest_edits": "yes"}, "suggest_edits"), ({"suggest_rewrite": 1}, "suggest_rewrite")],
    )
    def test_check_non_bool_suggest_edits_raises_value_error(
        self, client: Any, kwargs: dict[str, Any], param: str
    ) -> None:
        with pytest.raises(LenzUsageError) as exc:
            client.check("A.", **kwargs)
        assert exc.value.param == param
        with pytest.raises(LenzUsageError) as exc_wait:
            client.check_and_wait("A.", **kwargs)
        assert exc_wait.value.param == param

    def test_list_reviews_status_and_created_after_filters(self, client: Any) -> None:
        dt = datetime(2026, 12, 10, 9, 30, 0, tzinfo=timezone.utc)
        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews").respond(200, json={"items": [], "total": 0, "page": 1, "page_size": 20})
            client.list_reviews(status="completed", created_after="2026-12-01T00:00:00Z")
            assert dict(route.calls.last.request.url.params) == {
                "page": "1",
                "status": "completed",
                "created_after": "2026-12-01T00:00:00Z",
            }
            client.list_reviews(page=2, page_size=50, status="failed", created_after=dt)
            assert dict(route.calls.last.request.url.params) == {
                "page": "2",
                "page_size": "50",
                "status": "failed",
                "created_after": "2026-12-10T09:30:00+00:00",
            }

    @pytest.mark.parametrize(
        ("kwargs", "param"),
        [({"status": ""}, "status"), ({"status": "   "}, "status"), ({"created_after": ""}, "created_after")],
    )
    def test_list_reviews_rejects_blank_filters(self, client: Any, kwargs: dict[str, Any], param: str) -> None:
        with pytest.raises(LenzUsageError) as exc:
            client.list_reviews(**kwargs)
        assert exc.value.param == param

    def test_iter_reviews_forwards_status_and_created_after_across_pages_and_validates_eagerly(
        self, client: Any
    ) -> None:
        with pytest.raises(LenzUsageError) as exc:
            client.iter_reviews(status="")
        assert exc.value.param == "status"

        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews").mock(
                side_effect=[
                    respx.MockResponse(
                        200,
                        json={
                            "items": [{"review_id": "rev_f1", "status": "completed", "result": "clean"}],
                            "total": 2,
                            "page": 1,
                            "page_size": 1,
                        },
                    ),
                    respx.MockResponse(
                        200,
                        json={
                            "items": [{"review_id": "rev_f2", "status": "completed", "result": "clean"}],
                            "total": 2,
                            "page": 2,
                            "page_size": 1,
                        },
                    ),
                ]
            )
            items = list(client.iter_reviews(page_size=1, status="completed", created_after="2026-12-01T00:00:00Z"))
        assert [i.review_id for i in items] == ["rev_f1", "rev_f2"]
        assert route.call_count == 2
        for page_num, call in enumerate(route.calls, start=1):
            assert dict(call.request.url.params) == {
                "page": str(page_num),
                "page_size": "1",
                "status": "completed",
                "created_after": "2026-12-01T00:00:00Z",
            }
