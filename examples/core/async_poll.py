"""Async submit + manual poll — submit a check without blocking, then poll it.

Run:
    export LENZ_API_KEY=lenz_...
    python examples/core/async_poll.py

``check(..., wait=False)`` returns immediately with a ``check_id`` so your
caller can persist the handle or drive its own poll loop with
``client.get_check(check_id)``. For a single blocking call, use
``client.check_and_wait(...)`` instead; for production async flows, pass
``webhook_url=...`` and handle ``check.completed`` / ``check.failed``.
"""

from __future__ import annotations

import os
import time

from lenz_io import Lenz


def main() -> None:
    client = Lenz(api_key=os.environ.get("LENZ_API_KEY"))

    # 1. Submit asynchronously — returns immediately with a check_id.
    started = client.check(
        items=["Sharks don't get cancer."],
        verifier="fact",
        suggest_edits=True,
        wait=False,
    )
    print(f"Submitted: {started.check_id} (status={started.status})")

    # 2. Poll manually until terminal, honoring poll_after_seconds.
    current = started
    while current.status in ("queued", "running"):
        time.sleep(max(5, current.poll_after_seconds or 5))
        current = client.get_check(started.check_id)
        print(f"  status={current.status}")

    if current.status != "completed":
        code = current.failure.code if current.failure else current.status
        print(f"Check ended with status={current.status} ({code})")
        return

    print(f"Result: {current.result}")
    for f in current.findings:
        print(f"  [{f.verifier}] {f.verdict} (confidence={f.confidence}): {f.statement}")
        if f.rationale:
            print(f"    {f.rationale}")
        if f.suggestion and f.suggestion.rewrite:
            print(f"    Suggested rewrite: {f.suggestion.rewrite}")


if __name__ == "__main__":
    main()
