"""Review a draft across all verifiers and read unified ``findings[]``.

Run:
    export LENZ_API_KEY=lenz_...
    python examples/core/review_draft.py

One call extracts statements and citations from the draft, runs the verifiers
(``fact``, ``citation``, ``math``, ``visual``, ``logic``, ``reference``) up to
``max_checks`` (``>= 1``; omit it to check everything), and returns
``review.findings`` with suggested rewrites and character-offset edits, plus
``review.unchecked`` for anything past the budget.

``continue_review_and_wait`` then checks what the review left open, without
resubmitting the draft. Pass ``item_ids`` (from ``review.unchecked``) or
``verifiers`` to narrow it, and ``max_checks`` to cap it.

Pricing: 1 check per checked ``fact`` statement or ``citation``, and 1 check per
surfaced ``math``, ``visual``, ``logic``, or ``reference`` issue (clean internal
checks cost 0 extra checks, as do deeper fact investigations inside a review).
A continuation is charged at the same rates for the items it checks.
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


def print_findings(review: ReviewFull) -> None:
    print(f"\nResult: {review.result}")  # clean | needs_review | issues_found | incomplete | unchecked
    for f in review.findings:
        if f.triage in ("fix", "review"):
            print(f"- [{f.verifier}] {f.verdict} ({f.confidence or 'n/a'}): {f.statement}")
            if f.rationale:
                print(f"  {f.rationale}")
            if f.suggestion and f.suggestion.rewrite:
                print(f"  Suggested rewrite: {f.suggestion.rewrite}")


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

    print_findings(review)
    print(f"Checks charged: {review.credits.charged if review.credits else 'unknown'}")

    # Check what the review left open: items past max_checks, and any verifier
    # that had not finished finding its items when the review stopped.
    if not (review.unchecked or review.pending_verifiers):
        return
    print(f"\nContinuing: {len(review.unchecked or [])} unchecked item(s)")
    try:
        review = client.continue_review_and_wait(review.review_id, max_checks=30)
    except ReviewTimeoutError as exc:
        # The continuation keeps running: read it by its run_id, never resubmit.
        print("Still running; read it later with client.get_review:", exc.review_id, exc.run_id)
        return
    except ReviewFailedError as exc:
        print("The continuation failed or was cancelled:", exc.error_code, exc.hint)
        return
    except LenzError as exc:
        print("Could not continue the review:", exc.message, "(retryable)" if exc.retryable else "")
        return

    print_findings(review)  # earlier findings plus the new ones
    if review.continuation and review.continuation.credits:
        print(f"Checks charged by the continuation: {review.continuation.credits.charged}")


if __name__ == "__main__":
    main()
