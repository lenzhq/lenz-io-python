"""Canonical 2027-02-01 ``POST /review``, ``POST /review/file``,
``GET /reviews/{review_id}``, ``GET /reviews/{review_id}/export``,
``review_and_wait``, ``wait_for_review``, and ``review.*`` webhook tests.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from conftest import AnyClient, make_client

import lenz_io
from lenz_io import (
    AsyncLenz,
    Lenz,
    LenzError,
    LenzGoneError,
    LenzInvalidResponseError,
    LenzPipelineError,
    LenzRateLimitError,
    LenzTimeoutError,
    LenzUpstreamUnavailableError,
    LenzUsageError,
    LenzValidationError,
    LenzWebhooks,
    ReviewEvent,
    ReviewExport,
    ReviewFailed,
    ReviewFull,
    ReviewPolicy,
    ReviewStarted,
    ReviewTimeout,
    parse_webhook,
)
from lenz_io._shared import _parse_content_disposition_filename

pytestmark = pytest.mark.usefixtures("any_client")

BASE = "https://lenz.io/api/v1"
FIXTURES = Path(__file__).parent / "fixtures" / "contract"
SECRET = "whsec_test"


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture()
def client() -> Iterator[Any]:
    with make_client(api_key="lenz_test_abc123") as c:
        yield c


@pytest.fixture()
def no_sleep(any_client: AnyClient) -> list[float]:
    return any_client.slept


# ── submit ──────────────────────────────────────────────────────────────────


class TestSubmit:
    def test_returns_review_started_and_posts_the_text(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            started = client.review("The EU AI Act entered into force on 1 August 2024.")
        assert isinstance(started, ReviewStarted)
        assert started.review_id == "442b6aa9"
        assert started.status == "queued"
        body = json.loads(route.calls.last.request.content)
        assert body == {"text": "The EU AI Act entered into force on 1 August 2024.", "visibility": "private"}

    def test_policy_kwargs_sent_flat_at_top_level(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            client.review(
                "draft",
                max_checks=25,
                verifiers=["fact", "citation", "math"],
                suggest_edits=True,
                language="de",
                visibility="unlisted",
                webhook_url="https://example.com/hook",
            )
        body = json.loads(route.calls.last.request.content)
        assert body == {
            "text": "draft",
            "max_checks": 25,
            "verifiers": ["fact", "citation", "math"],
            "suggest_edits": True,
            "language": "de",
            "webhook_url": "https://example.com/hook",
            "visibility": "unlisted",
        }
        assert "escalate" not in body

    @pytest.mark.parametrize(
        ("webhook_url", "expected"),
        [(None, "absent"), ("", ""), ("https://example.com/hook", "https://example.com/hook")],
    )
    def test_webhook_url_has_three_states(self, client: Any, webhook_url: str | None, expected: str) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            client.review("draft", webhook_url=webhook_url)
        body = json.loads(route.calls.last.request.content)
        if expected == "absent":
            assert "webhook_url" not in body
        else:
            assert body["webhook_url"] == expected

    def test_idempotency_key_sent_and_reused_across_retries(self, client: Any, no_sleep: list[float]) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").mock(
                side_effect=[httpx.Response(502), httpx.Response(202, json=_load("review_accepted.json"))]
            )
            client.review("draft")
        keys = {c.request.headers["Idempotency-Key"] for c in route.calls}
        assert len(route.calls) == 2 and len(keys) == 1

    def test_409_conflict_naming_review_returns_it(self, client: Any, no_sleep: list[float]) -> None:
        with respx.mock(base_url=BASE) as r:
            r.post("/review").mock(
                side_effect=[
                    httpx.ReadError("dropped"),
                    httpx.Response(
                        409,
                        json={"detail": "still being created", "code": "idempotency_conflict", "review_id": "442b6aa9"},
                    ),
                ]
            )
            started = client.review("draft")
        assert started.review_id == "442b6aa9"
        assert started.settled_by_conflict is True

    def test_409_conflict_without_review_id_raises(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(
                409, json={"detail": "still being created", "code": "idempotency_conflict", "review_id": None}
            )
            with pytest.raises(LenzError) as exc:
                client.review("draft")
        assert exc.value.status_code == 409

    def test_validation_errors_before_network(self, client: Any) -> None:
        with pytest.raises(LenzUsageError) as e_blank:
            client.review("   ")
        assert e_blank.value.code == "blank_input"

        with pytest.raises(LenzUsageError) as e_ver:
            client.review("Draft.", verifiers="fact")  # type: ignore[arg-type]
        assert e_ver.value.param == "verifiers"

        with pytest.raises(LenzUsageError) as e_bad_ver:
            client.review("Draft.", verifiers=["unknown"])  # type: ignore[list-item]
        assert e_bad_ver.value.param == "verifiers"

        with pytest.raises(LenzUsageError) as e_ctx_url:
            client.review("https://example.com/article", context="Background")
        assert e_ctx_url.value.code == "conflicting_input"

        with pytest.raises(LenzUsageError) as e_ctx_len:
            client.review("Draft.", context="\U0001f525" * 1501)
        assert e_ctx_len.value.param == "context"

    def test_context_and_exclude_sources(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(202, json=_load("review_accepted.json"))
            client.review(
                "She won in 2024.",
                context="  Marie Curie biography.  ",
                exclude_sources=["example.com", "10.1000/xyz"],
            )
        body = json.loads(route.calls.last.request.content)
        assert body["context"] == "Marie Curie biography."
        assert body["exclude_sources"] == ["example.com", "10.1000/xyz"]

    def test_review_file_does_not_accept_context(self, client: Any) -> None:
        import inspect

        for cls in (Lenz, AsyncLenz):
            assert "context" not in inspect.signature(cls.review_file).parameters
            assert "context" not in inspect.signature(cls.review_file_and_wait).parameters


# ── errors ──────────────────────────────────────────────────────────────────


class TestErrors:
    def test_review_in_flight_raises_immediately(self, client: Any, no_sleep: list[float]) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review").respond(
                429, json=_load("error_review_in_flight_429.json"), headers={"Retry-After": "60"}
            )
            with pytest.raises(LenzRateLimitError) as exc:
                client.review("draft")
        assert route.call_count == 1
        assert no_sleep == []
        assert exc.value.code == "review_in_flight"
        assert exc.value.retry_after == 60

    @pytest.mark.parametrize("code", ["capacity", "upstream_unavailable"])
    def test_503_codes_raise_upstream_unavailable(self, client: Any, code: str, no_sleep: list[float]) -> None:
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(503, json={"detail": "busy", "code": code, "retry_after": 90})
            with pytest.raises(LenzUpstreamUnavailableError) as exc:
                client.review("draft")
        assert exc.value.retry_after == 90

    def test_422_validation_error_surfaces(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(
                422,
                json={"detail": "Invalid verifier", "code": "validation_error", "errors": [{"loc": ["verifiers"]}]},
            )
            with pytest.raises(LenzValidationError) as exc:
                client.review("draft")
        assert exc.value.code == "validation_error"
        assert exc.value.errors[0]["loc"] == ["verifiers"]

    def test_purged_review_is_gone(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            r.get("/reviews/442b6aa9").respond(
                410, json={"detail": "Review removed.", "code": "purged", "purged_at": "2027-02-20T00:00:00Z"}
            )
            with pytest.raises(LenzGoneError) as exc:
                client.get_review("442b6aa9")
        assert exc.value.purged_at == "2027-02-20T00:00:00Z"


# ── read & wait ─────────────────────────────────────────────────────────────


def _sequence(*names: str) -> list[httpx.Response]:
    return [httpx.Response(200, json=_load(n)) for n in names]


class TestGetAndWait:
    def test_get_review_returns_review_full(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews/442b6aa9").respond(200, json=_load("review_completed.json"))
            review = client.get_review("442b6aa9")
        assert isinstance(review, ReviewFull)
        assert review.result == "issues_found"
        assert review.credits.charged == 3
        assert len(review.findings) == 3
        assert "view" not in route.calls.last.request.url.params

    def test_polls_to_completed_and_fires_on_update_only_on_change(self, client: Any, no_sleep: list[float]) -> None:
        running = dict(_load("review_queued.json"), status="running", poll_after_seconds=15)
        updates: list[str] = []
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").mock(
                side_effect=[
                    httpx.Response(200, json=_load("review_queued.json")),
                    httpx.Response(200, json=_load("review_queued.json")),
                    httpx.Response(200, json=running),
                    httpx.Response(200, json=running),
                    httpx.Response(200, json=_load("review_completed.json")),
                ]
            )
            review = client.review_and_wait("draft", on_update=lambda rv: updates.append(rv.status))
        assert review.result == "issues_found"
        assert updates == ["queued", "running", "completed"]
        assert no_sleep == [10, 10, 15, 15]

    def test_poll_interval_has_a_five_second_floor_and_honours_longer_hint(
        self, client: Any, no_sleep: list[float]
    ) -> None:
        fast = dict(_load("review_queued.json"), status="running", poll_after_seconds=0)
        slow = dict(_load("review_queued.json"), status="running", poll_after_seconds=25)
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").mock(
                side_effect=[
                    httpx.Response(200, json=fast),
                    httpx.Response(200, json=slow),
                    httpx.Response(200, json=_load("review_completed.json")),
                ]
            )
            client.review_and_wait("draft")
        assert no_sleep == [5, 25]

    @pytest.mark.parametrize(
        ("fixture", "code"),
        [
            ("review_failed_no_claim.json", "no_checkable_claim"),
            ("review_failed_insufficient_credits.json", "insufficient_credits"),
        ],
    )
    def test_failed_terminal_raises_review_failed(
        self, client: Any, no_sleep: list[float], fixture: str, code: str
    ) -> None:
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").mock(side_effect=_sequence("review_queued.json", fixture))
            with pytest.raises(ReviewFailed) as exc:
                client.review_and_wait("draft")
        err = exc.value
        assert isinstance(err, LenzPipelineError)
        assert err.review_id == "442b6aa9"
        assert err.error_code == code
        assert err.retryable is False
        assert err.review is not None and err.review.result == "unchecked"

    def test_timeout_raises_with_the_last_body(self, client: Any) -> None:
        clock = [0.0]
        AnyClient.current.install_clock(clock)  # type: ignore[union-attr]
        running = dict(_load("review_queued.json"), status="running", poll_after_seconds=15)
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            get = r.get("/reviews/442b6aa9").respond(200, json=running)
            with pytest.raises(ReviewTimeout) as exc:
                client.review_and_wait("draft", timeout=40)
        assert isinstance(exc.value, LenzTimeoutError)
        assert exc.value.review_id == "442b6aa9"
        assert exc.value.partial is not None and exc.value.partial.status == "running"
        assert clock[0] == 40
        assert get.call_count == 3

    def test_transient_poll_errors_and_429_are_retried(self, client: Any, no_sleep: list[float]) -> None:
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").mock(
                side_effect=[
                    httpx.Response(503, headers={"Retry-After": "45"}),
                    httpx.Response(429, headers={"Retry-After": "40"}),
                    httpx.Response(200, json=_load("review_completed.json")),
                ]
            )
            review = client.review_and_wait("draft")
        assert review.status == "completed"
        assert no_sleep == [45, 40]

    def test_on_update_gets_a_copy_and_errors_are_swallowed(self, client: Any, no_sleep: list[float]) -> None:
        def mutate_and_boom(rv: ReviewFull) -> None:
            rv.findings.clear()
            raise RuntimeError("caller bug")

        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").respond(200, json=_load("review_completed.json"))
            review = client.review_and_wait("draft", on_update=mutate_and_boom)
        assert len(review.findings) == 3

    def test_stray_review_id_is_ignored(self, client: Any, no_sleep: list[float]) -> None:
        stray = dict(_load("review_completed.json"), review_id="deadbeef")
        with respx.mock(base_url=BASE) as r:
            r.post("/review").respond(202, json=_load("review_accepted.json"))
            r.get("/reviews/442b6aa9").mock(
                side_effect=[httpx.Response(200, json=stray), httpx.Response(200, json=_load("review_completed.json"))]
            )
            review = client.review_and_wait("draft")
        assert review.review_id == "442b6aa9"


# ── webhooks ────────────────────────────────────────────────────────────────


def _signed(payload: dict[str, Any]) -> tuple[bytes, dict[str, str]]:
    payload = dict(payload, delivered_at=datetime.now(timezone.utc).isoformat())
    raw = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
    return raw, {"X-Lenz-Signature": sig}


class TestWebhooks:
    def test_review_completed_and_failed(self) -> None:
        raw_ok, headers_ok = _signed(_load("review_webhook_completed.json"))
        ev_ok = LenzWebhooks(secret=SECRET).parse(raw_ok, headers_ok)
        assert isinstance(ev_ok, ReviewEvent)
        assert ev_ok.event == "review.completed"
        assert ev_ok.review is not None and ev_ok.review.findings[0].verdict == "Contradicted"

        raw_fail, headers_fail = _signed(_load("review_webhook_failed.json"))
        ev_fail = LenzWebhooks(secret=SECRET).parse(raw_fail, headers_fail)
        assert isinstance(ev_fail, ReviewEvent)
        assert ev_fail.event == "review.failed"
        assert ev_fail.review is not None and ev_fail.review.failure is not None
        assert ev_fail.review.failure.code == "no_checkable_claim"

    def test_parse_webhook_accepts_bytes_str_dict_and_rejects_non_objects(self) -> None:
        payload = _load("review_webhook_completed.json")
        for body in (json.dumps(payload).encode(), json.dumps(payload), payload):
            assert isinstance(parse_webhook(body), ReviewEvent)
        with pytest.raises(LenzUsageError):
            parse_webhook(b"[1, 2]")


# ── review_file, wait_for_review, export_review ─────────────────────────────


class TestReviewFileAndExport:
    def test_review_file_path_and_form_fields(self, client: Any, tmp_path: Path) -> None:
        file_path = tmp_path / "document.docx"
        file_path.write_bytes(b"PK\x03\x04fake docx content")

        with respx.mock(base_url=BASE) as r:
            route = r.post("/review/file").respond(
                202, json={"status": "queued", "review_id": "rev_docx_123", "kept": True}
            )
            started = client.review_file(
                file_path,
                max_checks=20,
                verifiers=["fact", "citation"],
                suggest_edits=True,
                supplied_sources=[{"text": "Source text", "title": "Doc"}],
                exclude_sources=["example.com"],
            )
        assert isinstance(started, ReviewStarted)
        assert started.review_id == "rev_docx_123" and started.kept is True
        content = route.calls.last.request.content
        assert b'name="max_checks"\r\n\r\n20' in content
        assert b'name="verifiers"' in content
        assert b'name="suggest_edits"\r\n\r\ntrue' in content
        assert b'name="supplied_sources"' in content
        assert b'name="exclude_sources"' in content

    def test_review_file_pdf_pages_images_and_audio(self, client: Any) -> None:
        with respx.mock(base_url=BASE) as r:
            route = r.post("/review/file").respond(202, json={"status": "queued", "review_id": "rev_1"})
            client.review_file(b"%PDF-1.4 fake", filename="test.pdf", start_page=2, end_page=8)
            assert b'name="start_page"\r\n\r\n2' in route.calls.last.request.content
            assert b'name="end_page"\r\n\r\n8' in route.calls.last.request.content

            stream = io.BytesIO(b"%PDF-1.4 fake")
            stream.name = "stream.pdf"
            client.review_file(stream)

            client.review_file(b"\x89PNG\r\n\x1a\nfake", filename="photo.png")
            assert route.calls.last.request.extensions["timeout"]["read"] == 90.0

            client.review_file(b"ID3fake", filename="podcast.mp3")
            assert route.calls.last.request.extensions["timeout"]["read"] == 150.0

    def test_review_file_validation_errors(self, client: Any, tmp_path: Path) -> None:
        pdf_path = tmp_path / "paper.pdf"
        pdf_path.write_bytes(b"%PDF-1.4 fake")
        docx_path = tmp_path / "paper.docx"
        docx_path.write_bytes(b"PK\x03\x04fake")

        with pytest.raises(LenzUsageError):
            client.review_file(b"bytes")
        with pytest.raises(LenzUsageError):
            client.review_file(b"bytes", filename="bad.xyz")
        with pytest.raises(LenzUsageError):
            client.review_file(tmp_path / "missing.docx")
        with pytest.raises(LenzUsageError):
            client.review_file(pdf_path, start_page=0)
        with pytest.raises(LenzUsageError):
            client.review_file(pdf_path, end_page=301)
        with pytest.raises(LenzUsageError):
            client.review_file(pdf_path, start_page=5, end_page=2)
        with pytest.raises(LenzUsageError):
            client.review_file(docx_path, start_page=1)

    def test_review_file_and_wait_and_wait_for_review(self, client: Any, no_sleep: list[float], tmp_path: Path) -> None:
        file_path = tmp_path / "report.pdf"
        file_path.write_bytes(b"%PDF-1.4 fake pdf")
        completed = dict(_load("review_completed.json"), review_id="rev_wait_789")
        with respx.mock(base_url=BASE) as r:
            r.post("/review/file").respond(202, json={"status": "queued", "review_id": "rev_wait_789"})
            r.get("/reviews/rev_wait_789").respond(200, json=completed)
            res1 = client.review_file_and_wait(file_path, start_page=1, end_page=3)
            res2 = client.wait_for_review("rev_wait_789")
        assert res1.result == "issues_found" and res2.result == "issues_found"

    def test_export_review_and_sanitization(self, client: Any) -> None:
        docx_bytes = b"PK\x03\x04annotated docx bytes"
        with respx.mock(base_url=BASE) as r:
            route = r.get("/reviews/rev_123/export").respond(
                200,
                content=docx_bytes,
                headers={
                    "Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    "Content-Disposition": "attachment; filename*=UTF-8''my%20annotated%20document.docx",
                    "X-Lenz-Export-Source": "original",
                },
            )
            res = client.export_review("rev_123")
        assert isinstance(res, ReviewExport)
        assert res.data == docx_bytes
        assert res.filename == "my annotated document.docx"
        assert res.source == "original"
        assert route.calls.last.request.url.params["format"] == "docx"

        with pytest.raises(LenzUsageError):
            client.export_review("rev_123", format="")

        with respx.mock(base_url=BASE) as r:
            r.get("/reviews/rev_123/export").respond(200, content=b"NOT_A_ZIP")
            with pytest.raises(LenzInvalidResponseError):
                client.export_review("rev_123")

        pdf_bytes = b"%PDF-1.7 annotated pdf bytes"
        with respx.mock(base_url=BASE) as r:
            route_pdf = r.get("/reviews/rev_123/export").respond(
                200,
                content=pdf_bytes,
                headers={"Content-Type": "application/pdf", "Content-Disposition": 'attachment; filename="out.pdf"'},
            )
            res_pdf = client.export_review("rev_123", format="pdf")
        assert res_pdf.data == pdf_bytes and res_pdf.filename == "out.pdf" and res_pdf.format == "pdf"
        assert route_pdf.calls.last.request.url.params["format"] == "pdf"

        with respx.mock(base_url=BASE) as r:
            r.get("/reviews/rev_123/export").respond(200, content=b"<html>not a pdf</html>")
            with pytest.raises(LenzInvalidResponseError):
                client.export_review("rev_123", format="pdf")

        assert (
            _parse_content_disposition_filename('attachment; filename="../../../etc/passwd.docx"', "d.docx")
            == "passwd.docx"
        )
        assert _parse_content_disposition_filename('attachment; filename="../../.."', "d.docx") == "d.docx"
        assert _parse_content_disposition_filename('attachment; filename="bad\x00.docx"', "d.docx") == "d.docx"


def test_review_names_are_public() -> None:
    for name in (
        "ReviewStarted",
        "ReviewFull",
        "ReviewPolicy",
        "Finding",
        "FailureBlock",
        "ReviewEvent",
        "ReviewFailed",
        "ReviewTimeout",
        "parse_webhook",
    ):
        assert name in lenz_io.__all__, name
    assert ReviewPolicy().max_checks is None
