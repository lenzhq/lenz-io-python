---
name: lenz-api
description: >-
  Check facts, figures, and citations in text, documents, or URLs using the Lenz Accuracy Verification API (/review, /extract, /check) and the official lenz-io Python and TypeScript/Node.js SDKs. Use when an agent needs to review documents across the five verifiers (fact, citation, math, visual, logic), extract statements, check citations (URLs, DOIs, legal citations), or integrate accuracy verification into publishing, research, or document workflows.
---

# Lenz Accuracy Verification API (`lenz-api`)

Lenz checks the facts, figures, and citations in your work so you can sign off or publish with confidence. An independent accuracy verification API for documents and publishing pipelines.

## Three Endpoints & Five Verifiers

### Endpoints

| Endpoint | Purpose | Returns |
|---|---|---|
| `POST /api/v1/review`, `POST /api/v1/review/file` | Review a whole draft, public URL, or uploaded file (`.docx`, `.pdf`, `.png`, `.jpg`, `.webp`, `.mp3`, `.m4a`, `.wav`, `.ogg`, `.webm`) across all five verifiers under a single `max_checks` budget (`0..100`, default `30`). Supports annotated `.docx` and `.pdf` export (`GET /api/v1/reviews/{review_id}/export`). | `findings[]`, `unchecked[]`, `outcome` |
| `POST /api/v1/extract`, `POST /api/v1/extract/file` | Pull checkable statements out of text, a public URL, or an uploaded file (up to 100, most check-worthy first; optional `focus` and `locate`). | `statements[]` (`{statement, positions}`) |
| `POST /api/v1/check` (`GET /api/v1/checks/{check_id}`) | Run one verifier (`fact`, `citation`, `math`, or `logic`) on 1 to 20 structured `items[]`. Fact checks are adaptive (HTTP `200` when settled immediately, `202` + poll when a full four-stage investigation runs; `check_and_wait` / `checkAndWait` handles both). There is no `depth` parameter on `/check`. | `findings[]`, `outcome` |

### Verifiers

- **`fact`** (`Fact check`): Verifies factual statements against independent primary and authoritative sources (or `supplied_sources`), returning `verdict`, `confidence`, `rationale`, and `fact` (`sources`; `sources_researched`, the count of candidate sources examined during research, or `None` when not reported; `url` to `/workbench/<id>` when a full report was generated; and owner-only `coverage`).
- **`citation`** (`Citation check`): Verifies URLs, DOIs, statutes, regulations, and cases against the cited source (`citation.cited`, `citation.source`, `citation.snippet`, `citation.registry`).
- **`math`** (`Math check`): Internal verifier for table sums, percentages, rates, and cross-section numbers. Clean checks pass silently (`0` checks); only surfaced issues emit a finding (`1` check).
- **`visual`** (`Visual check`): Internal verifier for figures, charts, and tables in `.pdf` and `.docx` uploads inside `/review/file`. Clean checks pass silently (`0` checks); only surfaced issues emit a finding (`1` check).
- **`logic`** (`Logic check`): Internal closed-book verifier for logical consistency across the document. Clean checks pass silently (`0` checks); only surfaced issues emit a finding (`1` check).

### Checks & Pricing

- **1 action = 1 check**:
  - `fact`: **1 check** per statement (full four-stage escalations inside `/review` and `/check` are prepaid — `0` extra checks; failed rows cost `0`).
  - `citation`: **1 check** per checked citation (unreadable sources and cached judgments cost `0`).
  - `math`, `visual`, `logic`: **0 checks** when clean; **1 check** when an issue (`is_issue: true`) is surfaced.
  - Standalone `/extract` and `/extract/file`: **1 check** per uncached call returning at least one statement (`0` checks when `statements` is empty or cached; bounded by 1,000 calls/account/day; extraction inside `/review` has no separate extraction fee).
  - Cache hits: **0 checks** (verdict cache is strictly per-account: 24 hours by default, 1 hour for time-sensitive statements; minting a new warranty certificate on a cached hit charges 1 check).
- **Wire field compatibility**: JSON payloads keep `credits` keys (`credits.charged`, `usage.credits`, `usage.costs`) for backwards compatibility.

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

client = Lenz()  # reads LENZ_API_KEY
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
print(review.outcome)  # clean | issues_found | incomplete | unchecked
for f in review.findings:
    if f.is_issue:
        print(f.verifier, f.verdict, f.confidence, f.statement)
        if f.rationale:
            print(" ", f.rationale)
        if f.suggestion and f.suggestion.rewrite:
            print("  Suggested rewrite:", f.suggestion.rewrite)

# Check any statements or citations left past max_checks, inheriting review context:
fact_overflow = [u for u in (review.unchecked or []) if u.verifier == "fact"]
if fact_overflow:
    more = client.check_and_wait(
        items=fact_overflow[:20],
        verifier="fact",
        review_id=review.review_id,
    )

# File upload (.docx, .pdf, .png, .jpg, .webp, .mp3, .m4a, .wav, .ogg, .webm) and annotated export:
# review_doc = client.review_file_and_wait("report.docx", max_checks=30, suggest_edits=True)
# export = client.export_review(review_doc.review_id, format="docx")
```

#### TypeScript / Node.js
```ts
import { Lenz } from "lenz-io";

const client = new Lenz(); // reads LENZ_API_KEY
const draft =
  "The EU AI Act entered into force on 1 August 2024. Fines for prohibited " +
  "practices reach 7% of global annual turnover, per " +
  "[the regulation](https://eur-lex.europa.eu/eli/reg/2024/1689/oj).";

const review = await client.reviewAndWait({
  text: draft,
  maxChecks: 30,
  suggestEdits: true,
});
console.log(review.outcome); // clean | issues_found | incomplete | unchecked
for (const f of review.findings) {
  if (f.is_issue) {
    console.log(f.verifier, f.verdict, f.confidence, f.statement);
    if (f.rationale) console.log(" ", f.rationale);
    if (f.suggestion?.rewrite) {
      console.log("  Suggested rewrite:", f.suggestion.rewrite);
    }
  }
}

const factOverflow = (review.unchecked ?? []).filter((u) => u.verifier === "fact");
if (factOverflow.length > 0) {
  const more = await client.checkAndWait({
    verifier: "fact",
    reviewId: review.review_id,
    items: factOverflow.slice(0, 20),
  });
  console.log(more.findings.length);
}
```

#### REST
```bash
curl -X POST https://lenz.io/api/v1/review \
  -H "Authorization: Bearer $LENZ_API_KEY" \
  -H "X-Lenz-API-Version: 2026-10-11" \
  -H "Content-Type: application/json" \
  -d '{"text": "Draft text...", "max_checks": 30, "suggest_edits": true}'
```

---

### 2. Extract Statements (`/extract`, `/extract/file`)

#### Python
```python
from lenz_io import Lenz

client = Lenz()
draft = "Acme Corp reported Q3 revenue of $12M, up 18% year over year."

extracted = client.extract(text=draft, focus="financial figures", locate=True)
for item in extracted.statements:
    print(item.statement, item.positions)
```

#### TypeScript / Node.js
```ts
import { Lenz } from "lenz-io";

const client = new Lenz();
const draft = "Acme Corp reported Q3 revenue of $12M, up 18% year over year.";

const extracted = await client.extract({
  text: draft,
  focus: "financial figures",
  locate: true,
});
for (const item of extracted.statements) {
  console.log(item.statement, item.positions);
}
```

#### REST
```bash
curl -X POST https://lenz.io/api/v1/extract \
  -H "Authorization: Bearer $LENZ_API_KEY" \
  -H "X-Lenz-API-Version: 2026-10-11" \
  -H "Content-Type: application/json" \
  -d '{"text": "Acme Corp reported Q3 revenue of $12M.", "locate": true}'
```

---

### 3. Run a Verifier Directly (`/check`)

`POST /api/v1/check` runs `fact`, `citation`, `math`, or `logic` on 1 to 20 items:
- `context`: optional disambiguation up to 1,000 characters on `fact` (entity/scope note, not treated as evidence) or surrounding passage up to 10,000 characters on `math` and `logic` (rejected on `citation`).
- `exclude_sources`: up to 20 URLs, DOIs, or bare domains (`"acme.com"`) excluded from `fact` retrieval (for example, your own site when checking your own draft).
- `review_id` + `items[].review_index`: attach follow-up checks to an existing review, inheriting its language, context, `supplied_sources`, and excluded domain while recording findings back onto the review.

#### Python
```python
from lenz_io import Lenz

client = Lenz()

# Fact verifier with disambiguation context and excluded self-domain:
fact_check = client.check_and_wait(
    items=["The Act's prohibited-practice rules applied from February 2025."],
    verifier="fact",
    context="Regulation (EU) 2024/1689 (EU AI Act)",
    exclude_sources=["ourblog.example.com"],
    suggest_rewrite=True,
)
for f in fact_check.findings:
    print(f.verdict, f.confidence, f.rationale)
    if f.fact and f.fact.sources:
        print("  Top source:", f.fact.sources[0].url)

# Citation verifier on structured statement + URL / DOI / legal cite items:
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
    if f.is_issue:
        print(f.verdict, f.rationale)
```

#### TypeScript / Node.js
```ts
import { Lenz } from "lenz-io";

const client = new Lenz();

const factCheck = await client.checkAndWait({
  verifier: "fact",
  items: ["The Act's prohibited-practice rules applied from February 2025."],
  context: "Regulation (EU) 2024/1689 (EU AI Act)",
  excludeSources: ["ourblog.example.com"],
  suggestRewrite: true,
});
for (const f of factCheck.findings) {
  console.log(f.verdict, f.confidence, f.rationale);
}

const citeCheck = await client.checkAndWait({
  verifier: "citation",
  items: [
    {
      statement: "Diamond sensors measure temperature inside a living cell.",
      doi: "10.1038/nature12373",
      citedYear: "2013",
    },
  ],
});
for (const f of citeCheck.findings) {
  if (f.is_issue) console.log(f.verdict, f.rationale);
}
```

#### REST
```bash
curl -X POST https://lenz.io/api/v1/check \
  -H "Authorization: Bearer $LENZ_API_KEY" \
  -H "X-Lenz-API-Version: 2026-10-11" \
  -H "Content-Type: application/json" \
  -d '{
    "verifier": "fact",
    "context": "Regulation (EU) 2024/1689 (EU AI Act)",
    "exclude_sources": ["ourblog.example.com"],
    "suggest_rewrite": true,
    "items": [{"statement": "The Act'\''s prohibited-practice rules applied from February 2025."}]
  }'
```

---

## Key Semantics

1. **Verdict labels on `findings[]`**:
   - **Accuracy verifiers (`fact`, `math`, `visual`, `logic`)**: `Accurate`, `Mostly accurate`, `Mixed`, `Mostly inaccurate`, `Inaccurate`, `No Public Record`.
   - **Citation verifier (`citation`)**: `Supported`, `Partly supported`, `Contradicted`, `Unsupported`, `Not checked`.
   - Branch on `finding.is_issue` (`bool`) to flag items that need attention before publishing. Verdicts are directional, not absolute.
2. **`"No Public Record"`**:
   - Returned when no public record in the evidence settles the statement. It is a completed finding, not an error, and does not mean the statement is inaccurate.
3. **Uncheckable inputs (`no_checkable_claim`)**:
   - Inputs with no checkable statement (opinion, prediction, greeting) return `status: "failed"` with `failure.code == "no_checkable_claim"` and cost `0` checks.
4. **Supplied reference documents (`supplied_sources`)**:
   - Pass up to 50 reference documents (up to 500,000 total characters, `supplied_sources=[{"title": "...", "text": "..."}]`) on `/review`, `/review/file`, or `/check` (or per-item `source_text` on citation checks) to check statements against your own reference documents alongside primary web and registry sources.
5. **Backwards-compatible legacy endpoints**:
   - `/assess`, `/verify`, `/verify/batch`, `/verifications`, and `/citecheck` remain live for existing integrations (`True` / `Mostly True` / `Mixed` / `Mostly False` / `False` / `No Public Record` wire enum, 1 check per claim or checked citation). New integrations should use `/review`, `/extract`, and `/check`.

## Developer Documentation (Markdown & OpenAPI)

- **Overview**: [https://lenz.io/developers.md](https://lenz.io/developers.md)
- **Quickstart**: [https://lenz.io/docs/quickstart.md](https://lenz.io/docs/quickstart.md)
- **Going to Production**: [https://lenz.io/docs/production.md](https://lenz.io/docs/production.md)
- **Error Reference**: [https://lenz.io/docs/errors.md](https://lenz.io/docs/errors.md)
- **Citation Checks**: [https://lenz.io/docs/citations.md](https://lenz.io/docs/citations.md)
- **Covered Verification**: [https://lenz.io/docs/coverage.md](https://lenz.io/docs/coverage.md)
- **OpenAPI 3.1 Spec**: [https://lenz.io/api/v1/openapi.json](https://lenz.io/api/v1/openapi.json)
