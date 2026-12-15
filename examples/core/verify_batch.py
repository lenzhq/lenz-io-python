"""Check up to 20 statements in one call with ``check_and_wait``.

Run:
    export LENZ_API_KEY=lenz_...
    python examples/core/verify_batch.py

``check_and_wait`` checks 1 to 20 statements in a single call, handles both
immediate (HTTP 200) and escalated async (HTTP 202) runs transparently, and
returns unified ``findings[]`` with per-item status and failure details.
"""

from __future__ import annotations

import os

from lenz_io import Lenz


def main() -> None:
    client = Lenz(api_key=os.environ.get("LENZ_API_KEY"))

    checked = client.check_and_wait(
        items=[
            "Sharks don't get cancer.",
            "The Eiffel Tower is 330m tall.",
            "Humans only use 10% of their brains.",
        ],
        verifier="fact",
        suggest_edits=True,
        timeout=180,
    )

    for f in checked.findings:
        if f.status == "completed":
            print(f"[{f.triage}] {f.statement} -> {f.verdict} (confidence={f.confidence})")
            if f.suggestion and f.suggestion.rewrite:
                print(f"  Suggested rewrite: {f.suggestion.rewrite}")
        else:
            reason = f.failure.detail if f.failure and f.failure.detail else "unknown"
            print(f"[failed] {f.statement} -> {reason}")


if __name__ == "__main__":
    main()
