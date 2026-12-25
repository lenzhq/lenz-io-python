"""Check statements and citations directly with ``check_and_wait``.

Run:
    export LENZ_API_KEY=lenz_...
    python examples/core/check_statements.py

``check_and_wait`` runs one verifier (``fact`` or ``citation``) on 1 to 20 items
and returns unified ``findings[]``. Fact checks are adaptive (1 check per
statement; deeper four-stage investigations cost 0 extra checks). Pass
``context`` for entity or scope disambiguation, or ``exclude_sources`` to skip
your own domain.

To check a whole document, or the items a review left unchecked, see
``review_draft.py``.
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
        suggest_edits=True,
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


if __name__ == "__main__":
    main()
