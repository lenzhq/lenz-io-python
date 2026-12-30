"""Type-checked only (``tests/test_result_typing.py`` runs ``mypy --strict``
on it): every call that returns a top-level result is a ``Result``, whose
``http_status`` and ``headers`` need no ``None`` check."""

from __future__ import annotations

from lenz_io import AsyncLenz, Lenz, Result
from lenz_io.errors import ResponseHeaders


def describe(result: Result) -> str:
    status: int = result.http_status
    headers: ResponseHeaders = result.headers
    return f"{status} {headers.get('x-request-id', '')}"


def every_call(client: Lenz) -> list[Result]:
    return [
        client.extract(text="Text."),
        client.get_review("r1"),
        client.list_reviews(),
        client.review("Draft."),
        client.review_and_wait("Draft."),
        client.continue_review("r1"),
        client.continue_review_and_wait("r1"),
        client.cancel_review("r1"),
        client.usage(),
        client.check(items=["A."]),
        client.check_and_wait(items=["A."]),
        client.list_checks(),
        client.get_check("chk_1"),
        client.cancel_check("chk_1"),
        client.list_certificates(),
        client.get_certificate("cert_1"),
    ]


async def every_async_call(client: AsyncLenz) -> list[Result]:
    return [
        await client.extract(text="Text."),
        await client.get_review("r1"),
        await client.list_reviews(),
        await client.review("Draft."),
        await client.review_and_wait("Draft."),
        await client.continue_review("r1"),
        await client.continue_review_and_wait("r1"),
        await client.cancel_review("r1"),
        await client.usage(),
        await client.check(items=["A."]),
        await client.check_and_wait(items=["A."]),
        await client.list_checks(),
        await client.get_check("chk_1"),
        await client.cancel_check("chk_1"),
        await client.list_certificates(),
        await client.get_certificate("cert_1"),
    ]
