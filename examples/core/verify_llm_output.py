"""Extract statements from LLM output and verify them in batches with ``check``.

When your pipeline generates text and wants per-statement control before
publishing, ``extract`` pulls out the checkable statements (up to 100, most
check-worthy first) and ``check_and_wait`` runs ``verifier="fact"`` on up to 20
statements per call, returning unified ``findings[]`` with verdicts, sources,
reasoning, and suggested rewrites.

For whole-document checks across facts, citations, math, and logic in one call,
use ``client.review_and_wait(text=LLM_OUTPUT)`` instead.

Run:
    export LENZ_API_KEY=lenz_...
    python examples/core/verify_llm_output.py
"""

from __future__ import annotations

import os

from lenz_io import Lenz

LLM_OUTPUT = """
The Eiffel Tower was completed in 1889 and stands 330 meters tall.
It was originally intended to be a temporary structure for the World's Fair.
Today it receives roughly 7 million visitors per year.
"""


def main() -> None:
    client = Lenz(api_key=os.environ.get("LENZ_API_KEY"))

    # Step 1: extract — enumerate checkable statements (1 check when >=1 statement and uncached).
    out = client.extract(text=LLM_OUTPUT)
    statements = [s.statement for s in out.statements]
    print(f"Extracted {len(statements)} statement(s).\n")

    # Step 2: check — verify up to 20 statements per call (1 check per statement;
    # deeper four-stage investigations run automatically at 0 extra checks).
    for i in range(0, len(statements), 20):
        batch = statements[i : i + 20]
        checked = client.check_and_wait(
            items=batch,
            verifier="fact",
            suggest_rewrite=True,
        )
        for f in checked.findings:
            if f.status == "failed":
                reason = f.failure.hint if f.failure and f.failure.hint else "failed"
                print(f"  [failed]            {f.statement} ({reason})")
                continue
            flagged = f.triage in ("fix", "review")
            flag = "ISSUE" if flagged else "OK"
            print(f"  [{flag:<5}] {f.verdict or '':<18} conf={f.confidence or '-':<7} {f.statement}")
            if flagged:
                if f.rationale:
                    print(f"          {f.rationale}")
                if f.suggestion and f.suggestion.rewrite:
                    print(f"          Rewrite: {f.suggestion.rewrite}")
                if f.fact and f.fact.sources:
                    print(f"          Source:  {f.fact.sources[0].title} ({f.fact.sources[0].url})")


if __name__ == "__main__":
    main()
