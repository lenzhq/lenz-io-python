# lenz-io

Official Python SDK and CLI for the [Lenz Accuracy Verification API](https://lenz.io/developers) (protocol `2027-02-01`) — check the facts, figures, logic, visuals, and citations in your work.

**Canonical three-operation surface across six verifiers:**

- `review` / `review_file` — review a whole draft, public URL, or uploaded file (`.docx`, `.pdf`, image, audio) across all six verifiers (`fact`, `citation`, `math`, `visual`, `logic`, `reference`) under one `max_checks` budget, returning unified `findings[]` with `suggestion.rewrite` / `suggestion.edits`, `unchecked[]`, and `pending_verifiers[]`. Continue open items with `continue_review`.
- `extract` / `extract_file` — synchronously pull verifiable factual statements out of text, a URL, or a file (`extracted.statements`), optionally narrowed with `focus` or located with `locate=True`.
- `check` — run the `fact` or `citation` verifier on 1 to 20 structured items and return unified `findings[]`.

## Install & First Call

Get an API key at [lenz.io/api-credentials](https://lenz.io/api-credentials):

```bash
pip install lenz-io           # Python SDK
pipx install "lenz-io[cli]"   # CLI
export LENZ_API_KEY=lenz_...
```

```python
from lenz_io import Lenz

client = Lenz()  # reads LENZ_API_KEY; sends X-Lenz-API-Version: 2027-02-01

# 1. /review — review a draft across all verifiers and read unified findings
review = client.review_and_wait(
    "The EU AI Act entered into force on 1 August 2024.",
    max_checks=30,
    suggest_edits=True,
)
for f in review.findings:
    if f.flagged:
        print(f.verifier, f.verdict, f.statement, f.suggestion.rewrite if f.suggestion else None)

# Continue any unchecked items or pending verifiers without resubmitting
if review.unchecked or review.pending_verifiers:
    review = client.continue_review_and_wait(review.review_id)

# 2. /extract — enumerate checkable statements in text
extracted = client.extract(text="The Great Wall of China is visible from space.")
statements = [s.statement for s in extracted.statements[:20]]

# 3. /check — run the fact or citation verifier on 1 to 20 items
if statements:
    checked = client.check_and_wait(items=statements, verifier="fact")
    for f in checked.findings:
        print(f.verdict, f.triage, f.confidence, f.rationale)
```

For `asyncio`, use `AsyncLenz` with the same methods awaited:

```python
from lenz_io import AsyncLenz

async with AsyncLenz() as client:
    checked = await client.check_and_wait(items=["Sharks don't get cancer."], verifier="fact")
    print(checked.findings[0].verdict)  # Contradicted
```

## Unified 5-Verdict Scale & 1-to-1 Triage

All six verifiers (`fact`, `citation`, `math`, `visual`, `logic`, `reference`) share one unified 5-verdict scale plus `Not checked`, with a 1-to-1 mapping to `finding.triage`:

| Verdict (`FindingVerdict`) | Triage (`FindingTriage`) | Meaning |
|---|---|---|
| `Supported` | `ok` | Evidence supports the statement or citation. |
| `Partly supported` | `review` | Partially supported; nuance, caveats, or missing context warrant review. |
| `Insufficient evidence` | `review` | No public record or source passage settles the statement. |
| `Partly contradicted` | `fix` | Materially inaccurate in part or partially contradicted by the evidence. |
| `Contradicted` | `fix` | Contradicted by primary/authoritative evidence or cited source. |
| `Not checked` | `not_checked` | Could not be settled (e.g., paywalled or unreadable cited page). |

Use `finding.triage` (or `finding.flagged`, which is `True` for `fix` and `review`) to gate workflows, and `review.result` / `check.result` (`clean`, `needs_review`, `issues_found`, `incomplete`, `unchecked`) for run-level decisions.

Exported `Literal` type aliases: `Verdict`, `FindingVerdict`, `FindingTriage`, `VerifierKind`, `CheckVerifierKind`, `FindingStatus`, `Confidence`, `RunStatus`, `RunResult`, `ExtractStatus`, `FailureClass`, `CoverageStatus`, `CoverageReason`, `CertificateStatus`, `ReviewExportFormat`, and `VERDICT_TO_TRIAGE`.

## Client Surface (`Lenz` & `AsyncLenz`)

### Reviews (`/review`, `/review/file`, `/reviews*`)

- `client.review(text, *, max_checks=None, verifiers=None, suggest_edits=False, language="", webhook_url=None, visibility="private", supplied_sources=None, exclude_sources=None, context=None, ...)` → `ReviewStarted`
- `client.review_and_wait(...)` → `ReviewFull` (raises `ReviewFailed` or `ReviewTimeout`)
- `client.review_file(file, *, max_checks=None, verifiers=None, suggest_edits=None, start_page=None, end_page=None, ...)` / `client.review_file_and_wait(...)` → upload `.docx`, `.pdf`, `.png`, `.jpg`, `.webp`, `.mp3`, `.m4a`, `.wav`, `.ogg`, `.webm`
- `client.get_review(review_id, *, triage=None, run_id=None)` → `ReviewFull`
- `client.wait_for_review(review_id, *, run_id=None, timeout=600.0, on_update=None)` → `ReviewFull`
- `client.continue_review(review_id, *, item_ids=None, verifiers=None, max_checks=None)` → `ReviewContinueAccepted | ReviewFull`
- `client.continue_review_and_wait(review_id, ...)` → `ReviewFull`
- `client.list_reviews(*, page=1, page_size=None, status=None, created_after=None)` → `ReviewList`
- `client.iter_reviews(...)` → lazy iterator of `ReviewListItem`
- `client.cancel_review(review_id, *, run_id=None)` → `ReviewFull`
- `client.delete_review(review_id)` → `bool`
- `client.export_review(review_id, *, format="docx")` → `ReviewExport` (`"docx"` or `"pdf"`)

### Extraction (`/extract`, `/extract/file`)

- `client.extract(*, text, language="", focus="", locate=None, context=None)` → `ExtractedClaims` (`out.statements`, `out.status` in `ready | no_checkable_claim | no_match`)
- `client.extract_file(file, *, language="", focus="", locate=None, start_page=None, end_page=None)` → `ExtractedClaims`

### Checks (`/check`, `/checks*`)

- `client.check(statement=None, *, items=None, statements=None, verifier="fact", suggest_edits=None, context=None, supplied_sources=None, exclude_sources=None, language="", visibility="", webhook_url=None, wait=None)` → `Check` (`verifier` is `"fact"` or `"citation"`)
- `client.check_and_wait(...)` → `Check` (raises `CheckFailed` or `CheckTimeout`)
- `client.list_checks(*, page=1, page_size=20, verifier=None, review_id=None, status=None, created_after=None)` → `CheckListPage`
- `client.get_check(check_id)` → `Check`
- `client.cancel_check(check_id)` → `Check`
- `client.delete_check(check_id)` → `bool`

### Warranty Certificates & Usage (`/certificates*`, `/me/usage`)

- `client.list_certificates(*, page=1, page_size=20, status=None, review_id=None, check_id=None, created_after=None)` → `CertificateListPage`
- `client.get_certificate(certificate_id)` → `Certificate`
- `client.usage()` → `Usage` (`usage.credits`, `usage.costs`, `usage.extract`, `usage.has_webhook_secret`)

### Response Metadata & Per-Call Options

Every top-level result inherits from `Result` with `.http_status`, `.headers`, `.idempotent_replayed`, and `.raw` (a deep copy of the JSON body as received). All methods support `timeout=`, `max_retries=`, and `extra_headers=`, and `client.with_options(...)` returns a lightweight copy sharing the connection pool.

## Webhooks

Verify HMAC-SHA256 signatures and parse typed canonical events with `LenzWebhooks`:

```python
from lenz_io import (
    CertificateTimestamped,
    CertificateWithdrawn,
    CheckEvent,
    LenzWebhooks,
    ReviewContinuationEvent,
    ReviewEvent,
)

webhooks = LenzWebhooks(secret="whsec_...")
event = webhooks.parse(raw_body, headers)
```

Supported event families: `review.{completed,failed,cancelled}`, `review.continuation.{completed,failed,cancelled}`, `check.{completed,failed,cancelled}`, `certificate.timestamped`, and `certificate.withdrawn`. Deduplicate deliveries on `event.event_id`.

## Command-Line Tool (`lenz`)

```bash
lenz login
lenz review draft.md --max-checks 50 --issues
lenz review --continue <review_id> --max-checks 20
lenz review report.docx --export annotated.docx
lenz extract "Einstein won the 1921 Nobel for relativity" --locate
lenz check "The EU AI Act took effect in March 2024." --verifier fact
lenz usage
lenz config
```

Every command supports `--json` (also automatic when stdout is not a TTY). `lenz review` exits `0` on `clean`, `1` on `issues_found` or `needs_review`, and `2` on anything else. `lenz check` exits `0` on a completed check response (inspect `--json` `result` / `findings[].triage` to gate CI), `1` on API/auth errors, and `2` on invalid usage.

## Examples & Documentation

- Runnable examples live in [`examples/core/`](examples/core/).
- Developer docs: [https://lenz.io/developers](https://lenz.io/developers)
- Error reference: [https://lenz.io/docs/errors](https://lenz.io/docs/errors)
