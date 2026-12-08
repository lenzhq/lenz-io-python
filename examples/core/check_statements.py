"""Run targeted verifiers with ``check_and_wait`` — fact, citation, and review overflow.

Run:
    export LENZ_API_KEY=lenz_...
    python examples/core/check_statements.py

``check_and_wait`` runs one verifier (``fact``, ``citation``, ``math``, or
``logic``) on 1 to 20 items and returns unified ``findings[]``. Fact checks are
adaptive (1 check per statement; deeper four-stage investigations cost 0 extra
checks). Pass ``context`` for entity or scope disambiguation, ``exclude_sources``
to skip your own domain, or ``review_id`` to check ``review.unchecked`` items in
the context of an existing review.
"""

from __future__ import annotations

import os

from lenz_io import Lenz


def main() -> None:
    client = Lenz(api_key=os.environ.get("LENZ_API_KEY"))

    # 1. Fact check with disambiguation context and excluded self-domain.
    fact = client.check_and_wait(
        items=[
            "The Act's prohibited-practice rules applied from 2 February 2025.",
            "Fines for prohibited practices reach 15% of global annual turnover.",
        ],
        verifier="fact",
        context="Regulation (EU) 2024/1689 (EU AI Act)",
        exclude_sources=["ourblog.example.com"],
        suggest_rewrite=True,
    )
    for f in fact.findings:
        print(f"[{f.verifier}] {f.verdict} (confidence={f.confidence}): {f.statement}")
        if f.rationale:
            print(f"  {f.rationale}")
        if f.triage in ("fix", "review") and f.suggestion and f.suggestion.rewrite:
            print(f"  Suggested rewrite: {f.suggestion.rewrite}")
        if f.fact and f.fact.sources:
            print(f"  Top source: {f.fact.sources[0].url}")
    print()

    # 2. Citation check on structured statement + DOI / URL / legal cite items.
    citations = client.check_and_wait(
        items=[
            {
                "statement": "Diamond sensors measure temperature inside a living cell.",
                "doi": "10.1038/nature12373",
                "cited_year": "2013",
            },
            {
                "statement": "Section 1983 provides a civil remedy for deprivation of federal rights.",
                "cite": "42 U.S.C. § 1983",
            },
        ],
        verifier="citation",
    )
    for f in citations.findings:
        print(f"[{f.verifier}] {f.verdict} (triage={f.triage}): {f.statement}")
    print()

    # 3. Follow up on overflow items past a review's max_checks budget.
    review = client.review_and_wait(
        text=(
            "Voyager 1 launched on 5 September 1977. Voyager 2 launched sixteen "
            "days earlier, on 20 August 1977. Voyager 1 crossed the heliopause in 2012."
        ),
        max_checks=1,
    )
    fact_overflow = [u for u in (review.unchecked or []) if u.verifier == "fact"]
    if fact_overflow:
        follow_up = client.check_and_wait(
            items=fact_overflow[:20],
            verifier="fact",
            review_id=review.review_id,
        )
        print(f"Checked {len(follow_up.findings)} overflow item(s) on review {review.review_id}.")


if __name__ == "__main__":
    main()
