"""Multi-language SDK behavior for canonical 2027-02-01 endpoints:
``review``, ``check``, ``extract``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
import respx
from conftest import make_client

from lenz_io import CheckItemInput, LenzError

pytestmark = pytest.mark.usefixtures("any_client")

DEFAULT_BASE = "https://lenz.io/api/v1"


@pytest.fixture()
def client() -> Iterator[Any]:
    with make_client(api_key="lenz_test_abc123") as c:
        yield c


def _body(route: respx.Route) -> dict[str, Any]:
    return json.loads(route.calls.last.request.content)


class TestOmitLanguageRegression:
    def test_review_check_extract_omit_language_when_default(self, client: Any) -> None:
        with respx.mock(base_url=DEFAULT_BASE) as r:
            r_rev = r.post("/review").respond(202, json={"review_id": "r1", "status": "queued"})
            r_chk = r.post("/check").respond(200, json={"check_id": "c1", "status": "completed", "findings": []})
            r_ext = r.post("/extract").respond(200, json={"status": "ready", "statements": []})
            client.review("The earth is flat.")
            client.check("The earth is flat.")
            client.extract(text="The earth is flat.", focus="")
        assert "language" not in _body(r_rev)
        assert "language" not in _body(r_chk)
        assert "language" not in _body(r_ext)
        assert "focus" not in _body(r_ext)


class TestExplicitLanguageAndFocus:
    def test_review_check_extract_send_language_and_auto(self, client: Any) -> None:
        with respx.mock(base_url=DEFAULT_BASE) as r:
            r_rev = r.post("/review").respond(202, json={"review_id": "r1", "status": "queued"})
            r_chk = r.post("/check").respond(
                200,
                json={"check_id": "c1", "verifier": "fact", "status": "completed", "language": "de", "findings": []},
            )
            r_ext = r.post("/extract").respond(200, json={"status": "ready", "statements": [], "language": "es"})
            client.review("Die Erde ist flach.", language="auto")
            chk = client.check("Die Erde ist flach.", language="de")
            ext = client.extract(text="x", language="es", focus="competidores")
        assert _body(r_rev)["language"] == "auto"
        assert _body(r_chk)["language"] == "de" and chk.language == "de"
        assert _body(r_ext) == {"text": "x", "language": "es", "focus": "competidores"}
        assert ext.language == "es"

    def test_422_unsupported_language_surfaces(self, client: Any) -> None:
        with respx.mock(base_url=DEFAULT_BASE) as r:
            r.post("/check").respond(422, json={"detail": "Unsupported language code 'xx'."})
            with pytest.raises(LenzError) as ei:
                client.check("x", language="xx")
        assert ei.value.status_code == 422 and "xx" in str(ei.value)

    def test_check_item_input_is_total_false_typed_dict(self) -> None:
        import lenz_io

        assert CheckItemInput.__total__ is False
        assert "CheckItemInput" in lenz_io.__all__
