"""Lenz quickstart — review a document, or compose ``extract`` and ``check``.

Run:
    export LENZ_API_KEY=lenz_...
    python examples/core/quickstart.py

Two integration paths, sharing the same ``findings[]`` output shape:

1. ``review_and_wait`` reviews a whole draft across all six verifiers
   (``fact``, ``citation``, ``math``, ``visual``, ``logic``, ``reference``)
   under a single ``max_checks`` budget and returns ``findings[]`` with
   suggested edits. ``continue_review_and_wait`` checks anything left past the
   budget (see ``review_draft.py``).
2. ``extract`` + ``check_and_wait`` exposes the composable parts so a custom
   pipeline can extract factual statements first, then run the ``fact`` or
   ``citation`` verifier on the ones it chooses.

Verdict cache hits within your account (24h default, 1h for time-sensitive
statements) return near-instantly and cost 0 checks. Use webhooks for
production async flows.
"""

from __future__ import annotations

import os

from lenz_io import Lenz


def main() -> None:
    client = Lenz(api_key=os.environ.get("LENZ_API_KEY"))

    # Path 1: review a draft in one call.
    draft = (
        "The EU AI Act entered into force on 1 August 2024. Fines for "
        "prohibited AI practices reach 15% of global annual turnover."
    )
    review = client.review_and_wait(text=draft, max_checks=30, suggest_edits=True)
    print(f"Review result: {review.result}")
    for f in review.findings:
        if f.triage in ("fix", "review"):
            print(f"  [{f.verifier}] {f.verdict}: {f.statement}")
            if f.suggestion and f.suggestion.rewrite:
                print(f"    Suggested rewrite: {f.suggestion.rewrite}")
    print()

    # Path 2: extract factual statements, then fact-check up to 20 per call.
    extracted = client.extract(text="Sharks don't get cancer. The Eiffel Tower is 330m tall.")
    statements = [s.statement for s in extracted.statements]
    print(f"Extracted {len(statements)} statement(s):")
    for s in statements:
        print(f"  - {s}")
    print()

    checked = client.check_and_wait(items=statements[:20], verifier="fact", suggest_edits=True)
    for f in checked.findings:
        if f.status == "failed":
            code = f.failure.code if f.failure else "failed"
            print(f"  [failed: {code}] {f.statement}")
            continue
        print(f"  {f.verdict:<18} conf={f.confidence or '-':<7} {f.statement}")
        if f.rationale:
            print(f"    {f.rationale}")
        if f.fact and f.fact.sources:
            print(f"    Top source: {f.fact.sources[0].url}")


if __name__ == "__main__":
    main()
