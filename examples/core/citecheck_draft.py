"""Check citations against their sources: does each source support what is written?

Run:
    export LENZ_API_KEY=lenz_...
    python examples/core/citecheck_draft.py

Two canonical paths returning unified ``findings[]``:

1. ``client.check_and_wait(..., verifier="citation")`` checks structured
   statement + URL / DOI / legal citation items directly.
2. ``client.review_and_wait(text, verifiers=["citation"])`` extracts links,
   DOIs, and legal citations from a raw draft and verifies them without running
   the other verifiers.

Pricing: 1 check per checked citation; citations whose sources could not be read
are not charged.
"""

from __future__ import annotations

import os

from lenz_io import Lenz, ReviewFailedError, ReviewTimeoutError

DRAFT = (
    "Water boils at 100 degrees Celsius at sea level, according to "
    "[the encyclopedia entry](https://en.wikipedia.org/wiki/Boiling_point)."
)


def main() -> None:
    client = Lenz(api_key=os.environ.get("LENZ_API_KEY"))

    # 1. Structured citation items via check_and_wait(verifier="citation").
    checked = client.check_and_wait(
        items=[
            {
                "statement": "Diamond sensors can measure temperature inside a living cell.",
                "doi": "10.1038/nature12373",
                "cited_year": "2013",
            },
        ],
        verifier="citation",
    )
    for f in checked.findings:
        print(f"[check] {f.verdict} (triage={f.triage}): {f.statement}")
        if f.citation and f.citation.snippet:
            print(f"  The source says: {f.citation.snippet}")

    # 2. Raw draft citation sweep via review_and_wait(verifiers=["citation"]).
    try:
        review = client.review_and_wait(DRAFT, verifiers=["citation"], max_checks=10)
    except ReviewTimeoutError as exc:
        print("Still running; read it later with client.get_review:", exc.review_id)
        return
    except ReviewFailedError as exc:
        print("The review failed:", exc.error_code, exc.hint)
        return

    print(f"[review] result={review.result}")
    for f in review.findings:
        print(f"  {f.verdict} (triage={f.triage}): {f.statement}")
        if f.citation and f.citation.snippet:
            print(f"    The source says: {f.citation.snippet}")


if __name__ == "__main__":
    main()
