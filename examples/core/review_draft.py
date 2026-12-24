"""Review a draft across all verifiers and read unified ``findings[]``.

Run:
    export LENZ_API_KEY=lenz_...
    python examples/core/review_draft.py

One call extracts statements and citations from the draft, runs the verifiers
(``fact``, ``citation``, ``math``, ``visual``, ``logic``) up to ``max_checks``
(omit it to check everything), and returns ``review.findings`` with suggested rewrites and
character-offset edits, plus ``review.unchecked`` for anything past the budget.

Pricing: 1 check per surfaced ``fact`` or checked ``citation`` finding, and 1
check per surfaced ``math``, ``visual``, or ``logic`` issue (clean internal
checks cost 0 checks; deeper fact investigations inside a review cost 0 extra
checks). ``review.credits.charged`` reports the total checks charged.
"""

from __future__ import annotations

import os

from lenz_io import Lenz, LenzError, ReviewFailedError, ReviewFull, ReviewTimeoutError

DRAFT = """
The EU AI Act entered into force on 1 August 2024, and its obligations for
general-purpose models applied from 2 August 2025. Fines for prohibited
practices reach 7% of global annual turnover, according to
[the regulation](https://eur-lex.europa.eu/eli/reg/2024/1689/oj).
"""


def show_progress(review: ReviewFull) -> None:
    settled = sum(1 for f in review.findings if f.status == "completed")
    print(f"  {review.status}: {settled} finding(s) ready")


def main() -> None:
    client = Lenz(api_key=os.environ.get("LENZ_API_KEY"))
    try:
        review = client.review_and_wait(
            DRAFT,
            max_checks=30,
            suggest_edits=True,
            on_update=show_progress,
        )
    except ReviewTimeoutError as exc:
        # The review keeps running: read it later by its id, never resubmit.
        print("Still running; read it later with client.get_review:", exc.review_id)
        return
    except ReviewFailedError as exc:
        print("The review failed:", exc.error_code, exc.hint)
        return
    except LenzError as exc:
        print("Could not run the review:", exc.message, "(retryable)" if exc.retryable else "")
        return

    print(f"\nResult: {review.result}")  # clean | needs_review | issues_found | incomplete | unchecked
    for f in review.findings:
        if f.triage in ("fix", "review"):
            print(f"- [{f.verifier}] {f.verdict} ({f.confidence or 'n/a'}): {f.statement}")
            if f.rationale:
                print(f"  {f.rationale}")
            if f.suggestion and f.suggestion.rewrite:
                print(f"  Suggested rewrite: {f.suggestion.rewrite}")
    if review.unchecked:
        print(f"Unchecked past budget: {len(review.unchecked)} item(s)")
    print(f"Checks charged: {review.credits.charged if review.credits else 'unknown'}")


if __name__ == "__main__":
    main()
