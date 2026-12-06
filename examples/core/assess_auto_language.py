"""Answer in the language of the text — ``language='auto'``.

Run:
    export LENZ_API_KEY=lenz_...
    python examples/core/assess_auto_language.py

Pass ``language='auto'`` on ``review`` / ``review_and_wait``, ``extract``,
``check`` / ``check_and_wait``, ``assess``, or ``verify`` / ``verify_and_wait``
and prose fields come back in the language of the submitted text. A concrete
code such as ``'es'`` always wins; leaving ``language`` out defaults to English.
``verify_batch`` and ``citecheck`` take concrete language codes rather than
``'auto'``. Verdict labels stay English on every endpoint.
"""

from __future__ import annotations

import os

from lenz_io import Lenz


def main() -> None:
    client = Lenz(api_key=os.environ.get("LENZ_API_KEY"))

    extracted = client.extract(text="Die Erde ist flach.", language="auto")
    print(f"detected language: {extracted.language}")  # 'de'

    checked = client.check_and_wait(
        items=[s.statement for s in extracted.statements],
        verifier="fact",
        language=extracted.language or "auto",
    )
    finding = checked.findings[0]
    print(f"verdict: {finding.verdict}")  # 'Inaccurate' (English label)
    print(f"language: {checked.language}")  # 'de'
    print(f"rationale: {finding.rationale}")  # German prose


if __name__ == "__main__":
    main()
