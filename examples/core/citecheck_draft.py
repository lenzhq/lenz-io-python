"""Check citations against their sources: does each source support what is written?

Run:
    export LENZ_API_KEY=lenz_...
    python examples/core/citecheck_draft.py

For structured statement-source items, prefer ``client.check_and_wait(..., verifier="citation")``,
which returns unified ``findings[]``. For a raw draft whose markdown links and
DOIs should be extracted and checked on their own, ``citecheck_and_wait``
remains supported.

Pricing: 1 check per checked citation; citations whose sources could not be read
are not charged.
"""

from __future__ import annotations

import os

from lenz_io import Citecheck, CitecheckFailedError, CitecheckTimeoutError, Lenz

DRAFT = (
    "Water boils at 100 degrees Celsius at sea level, according to "
    "[the encyclopedia entry](https://en.wikipedia.org/wiki/Boiling_point)."
)


def report_legacy(label: str, check: Citecheck) -> None:
    print(f"{label}: {check.result}")  # clean | needs_review | issues_found | incomplete | unchecked
    for row in check.citations:
        finding = row.result.finding if row.result else "pending"
        print(f"  {finding}: {row.cited_url or row.doi}")
    for issue in check.citation_issues:
        print(f"  ISSUE {issue.finding}: {issue.statement}")
        if issue.snippet:
            print(f"    The source says: {issue.snippet}")


def main() -> None:
    client = Lenz(api_key=os.environ.get("LENZ_API_KEY"))

    # Canonical: structured citation items via check_and_wait(verifier="citation").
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

    # Whole-draft citations via legacy citecheck_and_wait (or use review_and_wait):
    try:
        report_legacy("draft", client.citecheck_and_wait(DRAFT, max_citations=10))
    except CitecheckTimeoutError as exc:
        print("Still running; read it later with client.get_citecheck:", exc.citecheck_id)
    except CitecheckFailedError as exc:
        print("The check failed:", exc.error_code, exc.hint)


if __name__ == "__main__":
    main()
