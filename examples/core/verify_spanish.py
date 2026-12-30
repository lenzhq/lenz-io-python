"""Multi-language output — Spanish verification across 39 supported languages.

Run:
    export LENZ_API_KEY=lenz_...
    python examples/core/verify_spanish.py

Pass ``language='es'`` (or any of the 39 supported ISO 639-1 codes: en, es, de,
fr, it, pt, nl, sv, da, no, fi, bg, sr, ko, pl, ru, uk, hi, ar, ro, el, hu, cs,
sk, sl, mk, hr, tr, sq, lt, lv, et, be, ca, eu, is, ga, cy, mt; ``sr`` is
answered in the Latin script) and prose fields come back in that language.
Verdict labels stay English so callers can branch on them deterministically.
"""

from __future__ import annotations

import os

from lenz_io import Lenz


def main() -> None:
    client = Lenz(api_key=os.environ.get("LENZ_API_KEY"))

    checked = client.check_and_wait(
        items=["La Tierra es plana."],
        verifier="fact",
        language="es",
    )
    finding = checked.findings[0]
    print(f"verdict: {finding.verdict}")  # 'Contradicted' (English label)
    print(f"language: {checked.language}")  # 'es'
    print(f"statement: {finding.statement}")  # 'La Tierra es plana.'
    print(f"rationale: {finding.rationale}")  # Spanish prose


if __name__ == "__main__":
    main()
