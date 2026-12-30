---
name: lenz-api
description: >-
  Check facts, figures, and citations in text, documents, or URLs using the Lenz Accuracy Verification API (/review, /extract, /check, protocol 2027-02-01) and the official lenz-io Python and TypeScript/Node.js SDKs. Use when an agent needs to review documents across the six verifiers (fact, citation, math, visual, logic, reference), continue a finished review, extract factual statements, check citations (URLs, DOIs, legal citations), or integrate accuracy verification into publishing, research, or document workflows.
---

# Lenz Accuracy Verification API (`lenz-api`)

Lenz checks the facts, figures, logic, visuals, and citations in your work so you can sign off or publish with confidence. Protocol version: **`2027-02-01`**.

## Three Operations & Six Verifiers

### Endpoints

| Endpoint | Purpose | Returns |
|---|---|---|
| `POST /api/v1/review`, `POST /api/v1/review/file` | Review a whole draft, public URL, or uploaded file (`.docx`, `.pdf`, `.png`, `.jpg`, `.webp`, `.mp3`, `.m4a`, `.wav`, `.ogg`, `.webm`) across all six verifiers under a single `max_checks` budget (`>= 1`; omit to check everything). Pass `verifiers` to run a subset. Supports annotated `.docx` and `.pdf` export (`GET /api/v1/reviews/{review_id}/export`). | `findings[]`, `unchecked[]`, `pending_verifiers[]`, `result` |
| `POST /api/v1/reviews/{review_id}/continue` | Check what a finished review left open, without resubmitting the document. Optional `item_ids` or `verifiers` (not both) and `max_checks` (`>= 1`). HTTP `202` when queued (poll `GET /api/v1/reviews/{review_id}?run_id={run_id}`); HTTP `200` and 0 checks when nothing eligible remains. | `202`: `review_id`, `continuation`, `poll_after_seconds`; `200`: the review |
| `POST /api/v1/extract`, `POST /api/v1/extract/file` | Pull factual statements out of text, a public URL, or an uploaded file, synchronously (up to 100, most check-worthy first; optional `focus`, `locate`, and `context` on text). | `statements[]` (`{statement, positions}`) |
| `POST /api/v1/check` (`GET /api/v1/checks/{check_id}`) | Run the `fact` or `citation` verifier on 1 to 20 structured `items[]`. Fact checks are adaptive (HTTP `200` when settled immediately, `202` + poll when a full four-stage investigation runs; `check_and_wait` / `checkAndWait` handles both). | `findings[]`, `result` |

### Verifiers

- **`fact`** (`Fact check`): Verifies factual statements against independent primary and authoritative sources (or `supplied_sources`), returning `verdict`, `triage`, `confidence`, `rationale`, and `fact` (`sources`, `sources_researched`, `url`, and owner-only `coverage`). Runs on `/review`, `/review/file`, and `/check`.
- **`citation`** (`Citation check`): Verifies URLs, DOIs, statutes, regulations, and cases against the cited source (`citation.cited`, `citation.source`, `citation.snippet`, `citation.registry`). Runs on `/review`, `/review/file`, and `/check`.
- **`math`** (`Math check`): Checks table sums, percentages, rates, and cross-section numbers against the document itself.
- **`visual`** (`Visual check`): Checks figures, charts, and tables in `.pdf` and `.docx` uploads against the surrounding text. Runs on `/review/file` only.
- **`logic`** (`Logic check`): Checks logical consistency across the document.
- **`reference`** (`Reference check`): Checks internal cross-references, flagging missing or misdirected sections, clauses, schedules, tables, and figures.

`math`, `visual`, `logic`, and `reference` read the whole document, so run them through `/review` or `/review/file` (for example `verifiers=["math"]`). Clean internal checks pass silently; only surfaced issues emit a finding.

### Checks & Pricing

- **1 action = 1 check**:
  - `fact`: **1 check** per statement (full four-stage investigations inside `/review` and `/check` are prepaid: `0` extra checks; failed rows cost `0`).
  - `citation`: **1 check** per checked citation (unreadable sources and cached judgments cost `0`).
  - `math`, `visual`, `logic`, `reference` inside a review: **0 extra checks** when clean; **1 check** per surfaced issue. A clean review with no other checks charged costs **1 check**.
  - Continuing a review: the same rates for checked items; **0 checks** when nothing eligible remains.
  - Standalone `/extract` and `/extract/file`: **1 check** per uncached call returning at least one statement (`0` checks when `statements` is empty or cached; bounded by 1,000 calls/account/day).
  - Cache hits: **0 checks** (strictly per-account verdict cache: 24 hours by default, 1 hour for time-sensitive statements).
- **Wire field compatibility**: JSON payloads keep `credits` keys (`credits.charged`, `usage.credits`, `usage.costs`).

## Authentication & Installation

Set `LENZ_API_KEY` (`lenz_...`, issued at [https://lenz.io/api-credentials](https://lenz.io/api-credentials)):

```bash
export LENZ_API_KEY=lenz_...
pip install lenz-io           # Python SDK
pipx install "lenz-io[cli]"   # CLI
npm install lenz-io           # TypeScript / Node.js SDK
```

---

## Code Examples

### 1. Review a Document (`/review`, `/review/file`)

#### Python
```python
from lenz_io import Lenz

client = Lenz()  # reads LENZ_API_KEY; sends X-Lenz-API-Version: 2027-02-01
draft = (
    "The EU AI Act entered into force on 1 August 2024. Fines for prohibited "
    "practices reach 7% of global annual turnover, per "
    "[the regulation](https://eur-lex.europa.eu/eli/reg/2024/1689/oj)."
)

review = client.review_and_wait(
    text=draft,
    max_checks=30,
    suggest_edits=True,
)
print(review.result)  # clean | needs_review | issues_found | incomplete | unchecked
for f in review.findings:
    if f.triage in ("fix", "review"):
        print(f.verifier, f.verdict, f.confidence, f.statement)
        if f.rationale:
            print(" ", f.rationale)
        if f.suggestion and f.suggestion.rewrite:
            print("  Suggested rewrite:", f.suggestion.rewrite)

if review.unchecked or review.pending_verifiers:
    review = client.continue_review_and_wait(review.review_id)
```

#### REST
```bash
curl -X POST https://lenz.io/api/v1/review \
  -H "Authorization: Bearer $LENZ_API_KEY" \
  -H "X-Lenz-API-Version: 2027-02-01" \
  -H "Content-Type: application/json" \
  -d '{"text": "Draft text...", "max_checks": 30, "suggest_edits": true}'
```

---

### 2. Continue a Review (`/reviews/{review_id}/continue`)

```python
from lenz_io import Lenz, ReviewContinueAccepted

client = Lenz()
review = client.continue_review_and_wait("rev_a1b2c3d4", max_checks=20)
print(review.result, len(review.findings))
```

```bash
curl -X POST https://lenz.io/api/v1/reviews/rev_a1b2c3d4/continue \
  -H "Authorization: Bearer $LENZ_API_KEY" \
  -H "X-Lenz-API-Version: 2027-02-01" \
  -H "Idempotency-Key: $(uuidgen)" \
  -H "Content-Type: application/json" \
  -d '{"max_checks": 20}'
```

```bash
lenz review --continue <review_id> --max-checks 20
```

---

### 3. Extract Statements (`/extract`, `/extract/file`)

```python
from lenz_io import Lenz

client = Lenz()
draft = "Acme Corp reported Q3 revenue of $12M, up 18% year over year."

extracted = client.extract(text=draft, focus="financial figures", locate=True)
for item in extracted.statements:
    print(item.statement, item.positions)
```

```bash
curl -X POST https://lenz.io/api/v1/extract \
  -H "Authorization: Bearer $LENZ_API_KEY" \
  -H "X-Lenz-API-Version: 2027-02-01" \
  -H "Content-Type: application/json" \
  -d '{"text": "Acme Corp reported Q3 revenue of $12M.", "locate": true}'
```

---

### 4. Run a Verifier Directly (`/check`)

```python
from lenz_io import Lenz

client = Lenz()

fact_check = client.check_and_wait(
    items=["The Act's prohibited-practice rules applied from February 2025."],
    verifier="fact",
    context="Regulation (EU) 2024/1689 (EU AI Act)",
    exclude_sources=["ourblog.example.com"],
    suggest_edits=True,
)
for f in fact_check.findings:
    print(f.verdict, f.triage, f.confidence, f.rationale)

cite_check = client.check_and_wait(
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
for f in cite_check.findings:
    if f.flagged:
        print(f.verdict, f.rationale)
```

```bash
curl -X POST https://lenz.io/api/v1/check \
  -H "Authorization: Bearer $LENZ_API_KEY" \
  -H "X-Lenz-API-Version: 2027-02-01" \
  -H "Content-Type: application/json" \
  -d '{
    "verifier": "fact",
    "context": "Regulation (EU) 2024/1689 (EU AI Act)",
    "exclude_sources": ["ourblog.example.com"],
    "suggest_edits": true,
    "items": [{"statement": "The Act'\''s prohibited-practice rules applied from February 2025."}]
  }'
```

---

## Key Semantics

1. **Unified 5-verdict scale & 1-to-1 triage** (all six verifiers):
   - `Supported` -> `triage: "ok"`
   - `Partly supported` -> `triage: "review"`
   - `Insufficient evidence` -> `triage: "review"` (no public record or source passage settles the statement; completed finding, not an error)
   - `Partly contradicted` -> `triage: "fix"`
   - `Contradicted` -> `triage: "fix"`
   - `Not checked` -> `triage: "not_checked"` (could not be settled, e.g. unreadable cited source)
2. **Run-level `result`**: `clean`, `needs_review`, `issues_found`, `incomplete`, `unchecked` (null until the run ends).
3. **Uncheckable inputs (`no_checkable_claim`)**: Inputs with no checkable statement return `status: "failed"` with `failure.code == "no_checkable_claim"` and cost `0` checks.
4. **Supplied reference documents (`supplied_sources`)**: Pass up to 50 reference documents (up to 500,000 total characters) on `/review`, `/review/file`, or `/check` (or per-item `source_text` on citation checks).
5. **Webhooks**: `review.{completed,failed,cancelled}`, `review.continuation.{completed,failed,cancelled}`, `check.{completed,failed,cancelled}`, `certificate.timestamped`, and `certificate.withdrawn`. Deduplicate on `event_id`.

## Developer Documentation (Markdown & OpenAPI)

- **Overview**: [https://lenz.io/developers.md](https://lenz.io/developers.md)
- **Quickstart**: [https://lenz.io/docs/quickstart.md](https://lenz.io/docs/quickstart.md)
- **Going to Production**: [https://lenz.io/docs/production.md](https://lenz.io/docs/production.md)
- **Error Reference**: [https://lenz.io/docs/errors.md](https://lenz.io/docs/errors.md)
- **Citation Checks**: [https://lenz.io/docs/citations.md](https://lenz.io/docs/citations.md)
- **Covered Verification**: [https://lenz.io/docs/coverage.md](https://lenz.io/docs/coverage.md)
- **OpenAPI 3.1 Spec**: [https://lenz.io/api/v1/openapi.json](https://lenz.io/api/v1/openapi.json)
