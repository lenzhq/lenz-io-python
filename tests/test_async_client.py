"""Async-only invariants for ``AsyncLenz``: public surface parity with ``Lenz``,
docstrings, lazy import, async callbacks, cancellation & ``cancel_on_abort``,
connection pool reuse after cancellation, and concurrency isolation.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import inspect
import json
import logging
import subprocess
import sys
import threading
from collections.abc import Awaitable, Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

import lenz_io
from lenz_io import (
    AsyncLenz,
    Check,
    Lenz,
    LenzAPIError,
    LenzError,
    ReviewFull,
    async_client as async_module,
)

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "lenz_io"
KEY = "lenz_" + "0" * 32
FIXTURES = Path(__file__).parent / "fixtures" / "contract"

CHECK_RUNNING = {"check_id": "chk_1", "verifier": "fact", "status": "running", "findings": []}
CHECK_DONE = {"check_id": "chk_1", "verifier": "fact", "status": "completed", "result": "clean", "findings": []}
CHECK_CANCELLED = {"check_id": "chk_1", "verifier": "fact", "status": "cancelled", "findings": []}


def _load(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _no_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LENZ_API_KEY", raising=False)
    monkeypatch.delenv("LENZ_BASE_URL", raising=False)


@pytest.fixture()
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        await asyncio.sleep(0)

    monkeypatch.setattr(async_module, "_sleep", sleep)
    return slept


class Server:
    def __init__(self, routes: dict[tuple[str, str], list[Any]]) -> None:
        self.routes = {k: list(v) for k, v in routes.items()}
        self.requests: list[httpx.Request] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix("/api/v1")
        queue = self.routes.get((request.method, path))
        if not queue:
            raise AssertionError(f"unscripted {request.method} {path}")
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if callable(answer):
            answer = await answer(request)
        if isinstance(answer, dict):
            return httpx.Response(200, json=answer)
        assert isinstance(answer, httpx.Response)
        return answer

    def calls(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path.removeprefix("/api/v1") == path]

    def client(self, **kwargs: Any) -> AsyncLenz:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self))
        return AsyncLenz(api_key=KEY, http_client=http, **kwargs)


def _blocked(event: asyncio.Event) -> Callable[[httpx.Request], Awaitable[httpx.Response]]:
    async def answer(request: httpx.Request) -> httpx.Response:
        event.set()
        await asyncio.sleep(3600)
        raise AssertionError("never answered")

    return answer


# ── the surface ────────────────────────────────────────────────────────────

RENAMED = {"close": "aclose", "__enter__": "__aenter__", "__exit__": "__aexit__"}
PLAIN = {"iter_reviews", "with_options", "__init__"}
ASYNC_ONLY_PARAMS = {
    "review_and_wait": {"cancel_on_abort"},
    "review_file_and_wait": {"cancel_on_abort"},
    "wait_for_review": {"cancel_on_abort"},
    "continue_review_and_wait": {"cancel_on_abort"},
    "check_and_wait": {"cancel_on_abort"},
}


def _public(cls: type) -> list[str]:
    dunders = set(RENAMED) | set(RENAMED.values())
    return sorted(n for n, v in vars(cls).items() if callable(v) and (not n.startswith("_") or n in dunders))


def _norm(annotation: Any) -> str:
    text = str(annotation)
    text = text.replace("httpx.Client", "httpx.AsyncClient").replace("Iterator[", "AsyncIterator[")
    text = text.replace("AsyncAsyncIterator[", "AsyncIterator[")
    for job in ("[ReviewFull]", "[Check]"):
        text = text.replace(f"Callable[{job}, None]", f"Callable[{job}, Awaitable[object] | None]")
    return text.replace("_Client", "_AsyncClient")


def test_every_public_method_has_its_async_twin_and_matching_signature() -> None:
    sync_names = {RENAMED.get(n, n) for n in _public(Lenz)}
    assert sync_names == set(_public(AsyncLenz))
    for name in _public(Lenz):
        sync_fn = getattr(Lenz, name)
        async_fn = getattr(AsyncLenz, RENAMED.get(name, name))
        if name in PLAIN or name == "__exit__":
            assert not inspect.iscoroutinefunction(async_fn) or name == "__exit__", name
        else:
            assert inspect.iscoroutinefunction(async_fn), name
        sync_params = inspect.signature(sync_fn).parameters
        async_params = dict(inspect.signature(async_fn).parameters)
        for extra in ASYNC_ONLY_PARAMS.get(name, set()):
            param = async_params.pop(extra)
            assert param.kind is inspect.Parameter.KEYWORD_ONLY and param.default is False
        assert list(sync_params) == list(async_params), name
        for pname, p in sync_params.items():
            q = async_params[pname]
            assert (p.kind, p.default) == (q.kind, q.default), (name, pname)
            assert _norm(p.annotation) == str(q.annotation), (name, pname)
        if name not in ("close", "__enter__", "__exit__", "__init__"):
            assert _norm(inspect.signature(sync_fn).return_annotation) == str(
                inspect.signature(async_fn).return_annotation
            )


def test_docstrings_are_in_sync_and_async_lenz_is_lazy() -> None:
    spec = importlib.util.spec_from_file_location(
        "sync_async_docstrings", ROOT / "scripts" / "sync_async_docstrings.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.main(["", "--check"]) == 0
    assert "cancel_on_abort" in (AsyncLenz.review_and_wait.__doc__ or "")

    assert "AsyncLenz" in lenz_io.__all__
    code = "import sys, lenz_io; print('lenz_io.async_client' in sys.modules or 'AsyncLenz' not in dir(lenz_io))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "False"
    with pytest.raises(AttributeError):
        _ = lenz_io.NoSuchThing  # type: ignore[attr-defined]


def test_core_does_no_io_and_async_driver_never_blocks() -> None:
    def imports(tree: ast.Module) -> set[str]:
        out: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                out |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                out.add(node.module.split(".")[0])
        return out

    def attr_calls(tree: ast.Module) -> list[tuple[str, str, ast.Call]]:
        return [
            (ast.unparse(n.func.value), n.func.attr, n)
            for n in ast.walk(tree)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        ]

    for name in ("_core.py", "_polling.py"):
        tree = ast.parse((SRC / name).read_text(encoding="utf-8"))
        assert not imports(tree) & {"time", "asyncio", "threading"}, name
        calls = {(owner, attr) for owner, attr, _ in attr_calls(tree)}
        assert not {c for c in calls if c[1] in ("request", "send", "sleep", "monotonic")}, name
    tree = ast.parse((SRC / "async_client.py").read_text(encoding="utf-8"))
    calls = attr_calls(tree)
    assert not [c for c in calls if (c[0], c[1]) in (("time", "sleep"), ("httpx", "Client"))]
    awaited = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Await)}
    requests = [call for owner, attr, call in calls if owner == "self._client" and attr == "request"]
    assert requests and all(id(call) in awaited for call in requests)


def test_sync_client_sleeps_through_time_module(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr("lenz_io.client.time.sleep", slept.append)
    transport = httpx.MockTransport(lambda r: httpx.Response(503, json={"detail": "x"}))
    with Lenz(api_key=KEY, http_client=httpx.Client(transport=transport), max_retries=1) as client:
        with pytest.raises(LenzAPIError):
            client.usage()
    assert slept == [1.0]


# ── callbacks & cancellation ───────────────────────────────────────────────


async def test_async_on_update_is_awaited_with_a_copy_and_swallows_errors(
    no_sleep: list[float], caplog: pytest.LogCaptureFixture
) -> None:
    running = dict(_load("review_queued.json"), status="running")
    done = _load("review_completed.json")
    rid = done["review_id"]
    server = Server(
        {
            ("POST", "/review"): [httpx.Response(202, json={"review_id": rid, "status": "queued"})],
            ("GET", f"/reviews/{rid}"): [running, done],
        }
    )
    seen: list[str] = []

    async def on_update(review: ReviewFull) -> None:
        await asyncio.sleep(0)
        seen.append(review.status)
        review.status = "mutated"
        if len(seen) == 1:
            raise RuntimeError("caller bug")

    caplog.set_level(logging.DEBUG, logger="lenz_io")
    async with server.client() as client:
        result = await client.review_and_wait("Draft.", on_update=on_update)
    assert seen == ["running", "completed"]
    assert result.status == "completed"


async def _cancel_once_polling(client_call: Awaitable[Any], polled: asyncio.Event) -> None:
    task = asyncio.ensure_future(client_call)
    await polled.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_cancel_on_abort_for_check_and_review() -> None:
    polled_c = asyncio.Event()
    server_c = Server(
        {
            ("POST", "/check"): [httpx.Response(202, json={"check_id": "chk_1", "status": "queued"})],
            ("GET", "/checks/chk_1"): [_blocked(polled_c)],
            ("POST", "/checks/chk_1/cancel"): [CHECK_CANCELLED],
        }
    )
    async with server_c.client() as client:
        await _cancel_once_polling(client.check_and_wait("A.", cancel_on_abort=True), polled_c)
    assert len(server_c.calls("POST", "/checks/chk_1/cancel")) == 1

    polled_r = asyncio.Event()
    server_r = Server(
        {
            ("POST", "/review"): [httpx.Response(202, json={"review_id": "r1", "status": "queued"})],
            ("GET", "/reviews/r1"): [_blocked(polled_r)],
            ("POST", "/reviews/r1/cancel"): [{"review_id": "r1", "status": "cancelled", "findings": []}],
        }
    )
    async with server_r.client() as client:
        await _cancel_once_polling(client.review_and_wait("Draft.", cancel_on_abort=True), polled_r)
    cancels = server_r.calls("POST", "/reviews/r1/cancel")
    assert len(cancels) == 1
    assert cancels[0].url.params.get("run_id") == "r1"


async def test_cancel_on_abort_failures_and_aclose_wait(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(async_module, "_ABORT_CANCEL_BUDGET", 0.05)
    polled, cancel_sent = asyncio.Event(), asyncio.Event()
    server = Server(
        {
            ("POST", "/check"): [httpx.Response(202, json={"check_id": "chk_1", "status": "queued"})],
            ("GET", "/checks/chk_1"): [_blocked(polled)],
            ("POST", "/checks/chk_1/cancel"): [_blocked(cancel_sent)],
        }
    )
    caplog.set_level(logging.WARNING, logger="lenz_io")
    async with server.client() as client:
        await _cancel_once_polling(client.check_and_wait("A.", cancel_on_abort=True), polled)
    assert any("given up" in r.message for r in caplog.records)


async def test_second_cancellation_leaves_cleanup_running_and_aclose_waits() -> None:
    polled, cancel_sent, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_cancel(request: httpx.Request) -> httpx.Response:
        cancel_sent.set()
        await release.wait()
        return httpx.Response(200, json=CHECK_CANCELLED)

    server = Server(
        {
            ("POST", "/check"): [httpx.Response(202, json={"check_id": "chk_1", "status": "queued"})],
            ("GET", "/checks/chk_1"): [_blocked(polled)],
            ("POST", "/checks/chk_1/cancel"): [slow_cancel],
        }
    )
    client = server.client()
    task = asyncio.ensure_future(client.check_and_wait("A.", cancel_on_abort=True))
    await polled.wait()
    task.cancel()
    await cancel_sent.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(client._aborts) == 1
    asyncio.get_running_loop().call_later(0.01, release.set)
    await client.aclose()
    assert not client._aborts


class _Held(BaseHTTPRequestHandler):
    release = threading.Event()

    def do_GET(self) -> None:
        if self.path.endswith("/hold"):
            self.release.wait(5)
        body = json.dumps({"api": "ok"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture()
def local_server() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Held)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        _Held.release.set()
        server.shutdown()
        server.server_close()
        _Held.release.clear()


async def test_cancelled_request_gives_connection_back(local_server: str) -> None:
    http = httpx.AsyncClient(limits=httpx.Limits(max_connections=1))
    async with AsyncLenz(api_key=KEY, base_url=local_server, http_client=http, max_retries=0) as client:
        task = asyncio.ensure_future(client._request("GET", "/hold"))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.wait_for(client._request("GET", "/fine"), timeout=5) == {"api": "ok"}
    await http.aclose()


async def test_concurrent_calls_keep_their_own_keys_and_poll_in_parallel(no_sleep: list[float]) -> None:
    server = Server({("POST", "/check"): [httpx.Response(422, json={"code": "validation_error", "detail": "x"})]})
    async with server.client() as client:
        outcomes = await asyncio.gather(*(client.check(f"C{i}.") for i in range(10)), return_exceptions=True)
    keys = [r.headers["Idempotency-Key"] for r in server.requests]
    assert len(set(keys)) == 10
    for error in outcomes:
        assert isinstance(error, LenzError) and error.idempotency_key in keys

    s2 = Server(
        {
            ("POST", "/check"): [
                httpx.Response(202, json={"check_id": "chk_a", "status": "queued"}),
                httpx.Response(202, json={"check_id": "chk_b", "status": "queued"}),
            ],
            ("GET", "/checks/chk_a"): [
                {**CHECK_RUNNING, "check_id": "chk_a"},
                {**CHECK_DONE, "check_id": "chk_a"},
            ],
            ("GET", "/checks/chk_b"): [{**CHECK_DONE, "check_id": "chk_b"}],
        }
    )
    async with s2.client() as client:
        res_a, res_b = await asyncio.gather(client.check_and_wait("A."), client.check_and_wait("B."))
    assert isinstance(res_a, Check) and res_a.check_id == "chk_a"
    assert isinstance(res_b, Check) and res_b.check_id == "chk_b"
