# lenz-io

Official Python SDK for the [Lenz Accuracy Verification API](https://lenz.io/developers) — check the facts, figures, and citations in your work.

**Unified verification across documents and structured statements:**

- `review` — review a whole draft, public URL, or uploaded file in one call: extract statements and citations, run all six verifiers (`fact`, `citation`, `math`, `visual`, `logic`, `reference`) up to `max_checks`, and return `findings[]` with `suggestion.rewrite` and `suggestion.edits`, plus `unchecked[]` for anything past the budget. `continue_review` picks up those unchecked items later, without resubmitting the document.
- `extract` — pull factual statements out of any text, URL, or file in one synchronous call (`extracted.statements`), optionally narrowed with a `focus` or located with `locate=True`. 1 check per uncached call returning at least one statement (0 when none are found or cached; 1,000 calls/account/day cap).
- `check` — run the `fact` or `citation` verifier on 1 to 20 structured items and get back `findings[]`.

Legacy single-capability endpoints (`assess`, `verify`, `verify_batch`, `citecheck`) remain supported for existing integrations.

Built for teams shipping AI-generated content, client deliverables, or research
reports where accuracy and sourcing are on the line — from document pipelines
and due-diligence workflows to synchronous checks via `/check`.

## First call

Get a free API key, with free checks to start, at
[lenz.io/api-credentials](https://lenz.io/api-credentials), then:

```bash
pip install lenz-io
export LENZ_API_KEY=lenz_...
```

```python
from lenz_io import Lenz

client = Lenz()  # reads LENZ_API_KEY

# 1. /review — review a draft across all verifiers and read unified findings
review = client.review_and_wait(
    "The EU AI Act entered into force on 1 August 2024.",
    max_checks=30,
    suggest_edits=True,
)
for f in review.findings:
    if f.triage in ("fix", "review"):
        print(f.verifier, f.verdict, f.statement, f.suggestion.rewrite if f.suggestion else None)

# 2. /extract — enumerate checkable statements in text
extracted = client.extract(text="The Great Wall of China is visible from space.")
statements = [s.statement for s in extracted.statements]

# 3. /check — run the fact or citation verifier on 1 to 20 items
checked = client.check_and_wait(items=statements, verifier="fact")
for f in checked.findings:
    print(f.verdict, f.confidence, f.rationale)
```

Using asyncio? `AsyncLenz` has the same methods, awaited
([more](#using-lenz-from-async-code)): `async with AsyncLenz() as client:
review = await client.review_and_wait(...)`.

From there: [a review](#review-a-draft) of a draft, [the primitives](#quickstart--the-canonical-integration) on an
LLM answer, or [the command-line tool](#command-line-tool).

## Review a draft

One call runs the full workflow on a draft: it extracts factual statements and
citations, runs all six verifiers (`fact`, `citation`, `math`, `visual`,
`logic`, `reference`) up to `max_checks` (omit it to check everything), and returns unified
`review.findings` with suggested rewrites and character-offset edits, plus
`review.unchecked` for any extracted statements or citations past the budget.

```python
from lenz_io import Lenz

client = Lenz(api_key="lenz_...")

draft = """
The EU AI Act entered into force on 1 August 2024, and its obligations for
general-purpose models applied from 2 August 2025. Fines for prohibited
practices reach 7% of global annual turnover, according to
[the regulation](https://eur-lex.europa.eu/eli/reg/2024/1689/oj).
"""

review = client.review_and_wait(text=draft, max_checks=30, suggest_edits=True)
print(review.result)  # clean | needs_review | issues_found | incomplete | unchecked
for f in review.findings:
    if f.triage in ("fix", "review"):
        print(f.verifier, f.verdict, f.confidence, f.statement)
        if f.rationale:
            print(" ", f.rationale)
        if f.suggestion and f.suggestion.rewrite:
            print("  Suggested rewrite:", f.suggestion.rewrite)

# Past max_checks: check what is left; new results join review.findings
if review.unchecked or review.pending_verifiers:
    review = client.continue_review_and_wait(review.review_id)
```

**Controlling check volume.** Set `max_checks` (`>= 1`; omit it to check everything) to cap
total checks across all verifiers, and `suggest_edits=True` to compute
`suggestion.rewrite` and `suggestion.edits`. (`max_checks=0` is deprecated; use
[`extract`](#steering-extract) to list statements without checking them.)

```python
client.review_and_wait(
    text=draft,
    max_checks=50,  # cap on total checks across all verifiers (>= 1; omit to check everything)
    suggest_edits=True,  # compute suggestion.rewrite and suggestion.edits
    supplied_sources=[{"title": "Internal brief", "text": "..."}],  # optional reference docs
)
```

(Legacy fine-grained parameters — `max_assessments`, `max_verifications`,
`max_citations`, `verdicts`, and `confidence` — remain accepted for older
callers; prefer `max_checks`.)

**Reading the result.** `result` (`clean` | `needs_review` | `issues_found` | `incomplete` |
`unchecked`) is the top-level run result, `review.stats` holds the run counts
(`triage`, `completed`, `failed`, `unchecked`, `sources`, `domains`), and
`review.findings` holds every finding across all six verifiers (`Finding`,
exported from `lenz_io`):

- **External verifiers (`fact`, `citation`)** emit a `Finding` for every checked
  statement or citation (`triage` is `"fix"` or `"review"` when it needs
  attention before publishing, `"ok"` when it checks out, `"not_checked"` when
  it could not be checked).
  - `verifier == "fact"` populates `finding.fact` (`FactFindingDetail`:
    `sources` (key sources), `sources_researched` (count of candidate sources
    examined during research, `None` when not reported), `url` to
    `/workbench/<id>` when a full report was generated, and owner-only
    `coverage`).
  - `verifier == "citation"` populates `finding.citation`
    (`CitationFindingDetail`: `cited`, `source`, `reason`, `snippet`,
    `missing_quote`, `registry`, `hint`). Links and DOIs are read from `text`,
    so keep links as markdown (`[words](https://...)`); pasting rich text as
    plain text drops the URLs.
- **Internal verifiers (`math`, `visual`, `logic`, `reference`)** check quantitative
  calculations, figures/charts/tables in `.pdf` and `.docx` uploads, closed-book
  logical consistency, and internal cross-references across the document. Clean internal checks
  pass silently and cost `0` checks; only surfaced issues (`triage` in `("fix", "review")`)
  appear in `findings[]`.
- **Overflow (`review.unchecked`)** lists the items that were never run, such as
  those past `max_checks` (`UncheckedItem`: `item_id`, `verifier`, `statement`,
  `citation`, `positions`), at `0` cost. `review.pending_verifiers` names any
  verifier that had not finished finding its items when the review stopped.
  [Continue the review](#continue-a-review) to check both.
- Each located `Finding` and `UncheckedItem` carries `positions` (`Position`:
  `start` and `end` are Unicode code-point offsets into `text`, so
  `text[start:end]` is the exact span; for URL inputs `start` and `end` are
  `None` and `text` holds the passage).
- Legacy split lists (`issues`, `failures`, `claims`, `citations`,
  `citation_issues`, `citation_failures`, `more_claims`, `more_claim_locations`,
  `more_citations`) remain populated as deprecated compatibility fields.

<a id="continue-a-review"></a>
**Continuing a review.** `continue_review_and_wait` checks what a finished
review left open, using the document you already submitted. With no options it
runs every eligible item. Narrow it with `item_ids` or `verifiers` (one or the
other, not both), and cap it with `max_checks` (`>= 1`):

```python
# Everything that is left, up to 20 checks:
review = client.continue_review_and_wait(review.review_id, max_checks=20)

# Only some verifiers:
review = client.continue_review_and_wait(review.review_id, verifiers=["fact", "citation"])

# Only the items you pick:
picked = [u.item_id for u in (review.unchecked or []) if u.item_id and "Fines" in u.statement]
if picked:
    review = client.continue_review_and_wait(review.review_id, item_ids=picked)
```

Every `Finding` and `UncheckedItem` carries an opaque `item_id` (`itm_...`), for
all six verifiers. The helper returns the updated `ReviewFull`. It raises
`ReviewFailed` when the continuation ends `failed` or `cancelled`, and
`ReviewTimeout` after `timeout` seconds (600 by default).

To submit without waiting, call `continue_review`. It returns one of two types:

```python
from lenz_io import ReviewContinueAccepted

res = client.continue_review(review.review_id)
if isinstance(res, ReviewContinueAccepted):  # HTTP 202: a run is queued
    run_id = res.continuation.run_id
    review = client.get_review(res.review_id, run_id=run_id)
    if review.continuation:
        progress = review.continuation.progress
        print(review.continuation.status, progress.completed, "of", progress.total)
else:  # HTTP 200: nothing eligible remained, 0 checks
    review = res
```

`review.continuation` (`ReviewContinuation`) holds the run's `run_id`, `status`,
`progress` (`total`, `completed`, `failed`, `remaining`), `credits`, and
`failure`. It shows the active or most recent run unless you pass `run_id` to
`get_review`.

**Suggested edits.** `suggest_edits=True` populates `finding.suggestion`
(`Suggestion`: `rewrite` for the standalone corrected statement, and `edits` for
the minimal span replacements `{start, end, text, replacement}` in the draft's
own language) at `0` extra checks. Suggested edits are not re-verified
themselves; review them or run them through `check` before publishing. Two
findings that share a passage can propose overlapping spans — apply one of them,
from the end of the text back:

```python
review = client.review_and_wait(text=draft, suggest_edits=True)
edits = [e for f in review.findings if f.suggestion for e in f.suggestion.edits]
chars = list(draft)  # code points
taken_from = len(chars)
for e in sorted(edits, key=lambda e: e.start, reverse=True):
    if e.end <= taken_from and "".join(chars[e.start : e.end]) == e.text:  # no overlap, draft unchanged
        chars[e.start : e.end] = list(e.replacement)
        taken_from = e.start
edited = "".join(chars)
```

**Waiting.** `review_and_wait` polls on the review's own
`poll_after_seconds`. Pass `on_update=` to see each finding as soon as
it is in and each update to it as it lands; without it the helper is silent.
It raises `ReviewFailed` when the review fails (`review.failure.code` and
`review.failure.hint` say why; the exception's `error_code` keeps its 2.x spelling) and `ReviewTimeout` after `timeout` seconds (600 by default); the review
keeps running, and the error carries its `review_id` and the last body read.
To submit without waiting, `client.review(draft)` returns a `review_id`;
read it with `client.get_review(review_id)`, only the issues with
`client.get_review(review_id, view="issues")`, or poll it with
`client.wait_for_review(review_id)`.

To list previous reviews, `client.list_reviews(page=1, page_size=20, status=..., created_after=...)` returns one page (`ReviewList`), while `client.iter_reviews(page_size=100, status=..., created_after=...)` walks matching reviews on your account, page after page, newest first:

```python
for item in client.iter_reviews(page_size=100):
    print(item.review_id, item.status, item.result)
```

**Reviewing document, image, and audio files (.docx, .pdf, .png, .jpg, .webp, .mp3, .m4a, .wav, .ogg, .webm).** Instead of raw text, you can upload Word documents, PDFs, images, or audio files directly using `review_file` and `review_file_and_wait`. URL inputs also accept Google Docs, YouTube videos, direct PDF URLs (`.pdf`, `arxiv.org/pdf/<id>`), direct image links, and direct audio links alongside web articles. Pass a file path, `pathlib.Path`, open binary reader, or raw `bytes`:

```python
# Submit and wait for a Word document, PDF, image, or audio recording:
review = client.review_file_and_wait("report.docx")
review_audio = client.review_file_and_wait("podcast.mp3")
review_img = client.review_file_and_wait("infographic.png")

# Or submit without waiting and poll later:
started = client.review_file("report.pdf")
review = client.wait_for_review(started.review_id)
```

**Exporting annotated documents (.docx, .pdf).** Export an annotated `.docx` (with Word comments and tracked changes for every flagged issue) or a printable sign-off `.pdf` report:

```python
export = client.export_review(review.review_id, format="docx")  # or format="pdf"
with open(export.filename or "annotated.docx", "wb") as f:
    f.write(export.data)
```

A runnable version, with the errors handled:
[`examples/core/review_draft.py`](examples/core/review_draft.py).

**Checks.** 1 check per surfaced `fact` or checked `citation` finding, and 1
check per surfaced `math`, `visual`, `logic`, or `reference` issue (clean internal checks
cost 0 checks, and deeper four-stage fact investigations inside a review cost 0
extra checks); `review.credits.charged` reports the checks charged. A resend
with the same `Idempotency-Key` within 24 hours returns the same review; a new
key is a new review.

**From the terminal.** `lenz review draft.md` streams progress as findings
settle. The exit code is the result, for CI: `0` clean, `1` issues found or
needs review, `2` anything else (incomplete, unchecked, failed, timed out, or an
error).
`--issues` prints only the issues, `--json` the review body, `--max-checks N`
caps total checks across verifiers (legacy `--max-assessments N`,
`--max-verifications N`, and `--max-citations N` still work), and `--detach`
prints the `review_id` for `lenz review --resume <id>` (and exits `0`: it
submitted, it did not review). `lenz review --continue <review_id>` checks what
a finished review left open; add `--max-checks N`, `--verifier VERIFIER`, or
`--item-id ITEM_ID` to narrow it. By default the CLI checks up to 20 cited sources
as well (1 check per checked citation); a source issue exits `1` like any other
issue.

## Check statements and citations directly

`client.check` and `client.check_and_wait` run one verifier (`fact` or
`citation`) on 1 to 20 structured items and return unified `findings[]`
(`Check`). The other four verifiers read the whole document, so they run inside
`review` / `review_file`: pass `verifiers=["math"]` or `verifiers=["logic"]` to
run just one. Fact checking is adaptive and
takes no `depth` parameter: HTTP `200` when the check settles immediately, or
`202` when a full four-stage investigation runs (`check_and_wait` handles both
transparently at `1` check per statement).

```python
# Fact verifier with disambiguation context and excluded self-domain:
fact = client.check_and_wait(
    items=["The Act's prohibited-practice rules applied from 2 February 2025."],
    verifier="fact",
    context="Regulation (EU) 2024/1689 (EU AI Act)",  # <= 1,000 chars on fact (scope, not evidence)
    exclude_sources=["ourblog.example.com"],  # <= 20 URLs, DOIs, or bare domains
    suggest_edits=True,
)

# Citation verifier on structured statement + URL / DOI / legal cite items:
citations = client.check_and_wait(
    items=[
        {
            "statement": "Water boils at 100 degrees Celsius at sea level.",
            "url": "https://en.wikipedia.org/wiki/Boiling_point",
        },
        {
            "statement": "Diamond sensors can measure temperature in a living cell.",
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
```

Key options on `check` and `check_and_wait`:

- `context`: up to `1,000` characters of entity or scope disambiguation on
  `verifier="fact"` (not treated as evidence; rejected on `citation`; may also
  be set per item via `items[].context`).
- `exclude_sources`: up to `20` `http(s)` URLs, DOIs, or bare domains
  (`"example.com"`) excluded from `fact` retrieval.
- `supplied_sources`: up to `50` caller-supplied reference documents (`500,000`
  total characters), or per-item `source_text` on `citation`.
Deprecated on `check`, and still accepted: `verifier="math"` and
`verifier="logic"` (use `review(..., verifiers=[...])`), and `review_id` with
`items[].review_index` (use [`continue_review_and_wait`](#continue-a-review)).

`check_and_wait` raises `CheckFailed` when the check fails and `CheckTimeout`
after `timeout` seconds (`600` by default; poll later with `get_check(check_id)`
or stop with `cancel_check(check_id)`). Runnable walkthrough:
[`examples/core/check_statements.py`](examples/core/check_statements.py).

For whole-draft standalone citation sweeps (where markdown links and DOIs are
extracted from raw text without running the other verifiers), legacy
`citecheck` / `citecheck_and_wait` remains supported — see
[`examples/core/citecheck_draft.py`](examples/core/citecheck_draft.py).

## Command-line tool

The same workflow from your terminal — review files and drafts, extract
statements, run individual verifiers, and inspect full reports. Ships inside
this package behind the `cli` extra (quotes matter — bare brackets are a glob in
zsh):

```bash
pipx install "lenz-io[cli]"      # isolated CLI install (recommended)
pip install "lenz-io[cli]"       # or into your current environment
```

```bash
lenz login                       # paste an API key (get one at lenz.io/api-credentials)
lenz review draft.md             # review a draft across all verifiers that apply
lenz review draft.md --max-checks 50 --issues   # cap total checks and print only issues
lenz review --continue <review_id>                    # check what a finished review left open
lenz review --continue <review_id> --max-checks 20    # ...up to 20 more checks
lenz review --continue <review_id> --verifier citation  # ...one verifier only
lenz review --continue <review_id> --item-id <item_id>  # ...one item only
lenz review report.docx          # review Word document, PDF, image, or audio file directly
lenz review report.docx --export annotated.docx  # save annotated Word document with comments
lenz extract "Einstein won the 1921 Nobel for relativity"   # 1 check when statements are found
lenz extract "$(cat deck.txt)" --focus "market size"        # only the statements you want
lenz extract "$(cat draft.txt)" --locate                    # character offsets for each statement
lenz extract "Die Erde ist flach." --language auto           # statements in the text's own language
lenz extract report.pdf                                        # extract from docx, pdf, image, or audio
lenz check "The EU AI Act took effect in March 2024."          # adaptive fact check (1 check)
lenz check "The Act took effect in March 2024." --context "EU AI Act" --exclude-sources example.com
lenz usage                       # checks left, quota, and when they reset
lenz config                      # show which key/base URL is in use
# Legacy single-capability commands (still supported):
lenz assess  "<claim 1>" "<claim 2>"                           # up to 20 claims
lenz verify  "Water boils at 90C at sea level"                 # standalone verification report
lenz status  <task_id>           # non-blocking: poll a verify task's progress
lenz show    <verification_id>   # full report — sources, warnings, and panel review (-c for concise)
lenz citecheck draft.md          # standalone citation sweep on a draft
```

Every command takes `--json` for a clean machine-readable object (also emitted
automatically when stdout is not a TTY, so pipes Just Work). Errors in `--json`
mode are `{"error": {"code", "message", "status"}}` on stdout with a nonzero
exit (an out-of-checks run keeps wire `"code": "no_credits"` and adds
`upgrade_url`). `lenz usage` leads with the balance:

```text
Lenz usage  (Pro plan)
  1300 checks left  (140 / 1320 quota + 120 extra · 1 check each)
  Extract:  4 / 1000 today  (1 check when statements are found; 0 if empty or cached)
  Checks reset in 3 days (Jan 1, 2027)
```

`verify` blocks with a progress spinner; Ctrl-C prints a
`lenz verify --resume <task_id>` handle so a long run isn't lost. Key resolution
order is `--api-key` flag → `LENZ_API_KEY` → `~/.config/lenz/config.json`.

**Scripting the lifecycle (no blocking).** `verify --detach` returns a
`task_id` immediately; poll it with `status` and read the full report with
`show` once it completes:

```bash
tid=$(lenz verify "<claim>" --detach --json | jq -r .task_id)
lenz status "$tid" --json | jq -r .status          # processing → completed
lenz show <verification_id> --json                 # full report once done
```

If the input holds several claims, `status` reports `needs_input` and lists
them; resolve it non-interactively by index (spawns one verification per pick):

```bash
lenz verify --resume "$tid" --claim 1,3 --detach --json   # → spawned task_ids
```

## Quickstart — the canonical integration

When a custom pipeline wants per-statement control instead of a single
`review_and_wait` call, compose `extract` and `check_and_wait`:

```python
from lenz_io import Lenz

client = Lenz(api_key="lenz_...")

# 1. extract — pull factual statements out of any text (synchronous)
#    add focus="..." to narrow it to the statements you care about
extracted = client.extract(text=llm_output)
statements = [s.statement for s in extracted.statements]

# 2. check — fact-check up to 20 statements per call
checked = client.check_and_wait(
    items=statements[:20],
    verifier="fact",
    suggest_edits=True,
)
for f in checked.findings:
    if f.status == "failed":
        print("failed", f.failure.code if f.failure else "", f.statement)
        continue
    print(f.verdict, f.confidence, f.statement)
    if f.rationale:
        print("  ", f.rationale)
    if f.suggestion and f.suggestion.rewrite:
        print("  rewrite:", f.suggestion.rewrite)
    if f.fact and f.fact.url:
        print("  report:", f.fact.url)
```

`check_and_wait` takes 1 to 20 `fact` or `citation` items per call and returns
one `Finding` for each. An item that could not be
evaluated comes back with `status == "failed"`, `failure.code` (see
[One failure vocabulary](#one-failure-vocabulary)), `failure.retryable`, and
`failure.hint`, and is not charged.

When `suggest_edits=True`, findings where the evidence establishes a
correction carry `suggestion.rewrite` at no extra check (not emitted for
`verifier="citation"`). For `suggestion.edits`, the span replacements in your
draft, use `review_and_wait`. Suggested
edits are not re-verified themselves — review them or run them through `check`
before publishing.

Fact checks are cached per account for **24 hours** by default (**1 hour** for
time-sensitive statements). Cache hits within your own account return
near-instantly and cost `0` checks (unless a new warranty certificate is minted
on a qualifying business plan).

## How verification works

When a factual statement runs through the full pipeline, Lenz runs multiple
models across four stages:

Framing → Research → Panel Review → Conclusion.

- **Framing** rewrites the statement as a precise, falsifiable claim so the
  system evaluates what is actually being asserted.
- **Research** runs multiple queries and selects external sources for
  authority, recency, and relevance.
- **Panel Review** has three independent reviewers, on models from different
  vendors, evaluate the verified evidence for source quality, evidence fit, and
  claim precision.
- **Conclusion** synthesizes the trace into a verdict, confidence band,
  rationale, and source list (with a 1–10 score on full verification reports at
  `/workbench/<id>`).

## Quickstart demo

```python
from lenz_io import Lenz

client = Lenz(api_key="lenz_...")

checked = client.check_and_wait(items=["Sharks don't get cancer."], verifier="fact")
f = checked.findings[0]
print(f.verdict, f.confidence)
# Inaccurate high

for source in (f.fact.sources if f.fact else [])[:3]:
    print(" -", source.title, source.url)
```

Repeat calls on your own account hit your per-account verdict cache (24 hours
by default, 1 hour for time-sensitive statements) at `0` checks. Use webhooks
for production async flows.

> **Get your webhook secret here →** [lenz.io/api-credentials](https://lenz.io/api-credentials)

## What you get on the client

- **`client.review(text=..., max_checks=30, verifiers=..., suggest_edits=False, ...)`** / **`client.review_and_wait(...)`** → `ReviewStarted` / `ReviewFull`. Review a draft or public URL across all six verifiers (`fact`, `citation`, `math`, `visual`, `logic`, `reference`), or a subset via `verifiers=`, returning `findings[]` and `unchecked[]`. Manage reviews with **`get_review`** (`run_id=` selects a continuation), **`wait_for_review`**, **`list_reviews`** (filterable by `status` and `created_after`), **`iter_reviews`**, **`export_review(review_id, format="docx" | "pdf")`**, **`cancel_review`** (`run_id=` stops only that run), and **`delete_review`**.
- **`client.review_file(file=..., ...)`** / **`client.review_file_and_wait(...)`** → `ReviewStarted` / `ReviewFull`. Upload `.docx`, `.pdf` (optional 1-indexed `start_page` / `end_page`), images (`.png`, `.jpg`, `.jpeg`, `.webp`), or audio recordings (`.mp3`, `.m4a`, `.wav`, `.ogg`, `.webm`) from a path, `pathlib.Path`, binary reader, or `bytes`.
- **`client.continue_review(review_id, item_ids=..., verifiers=..., max_checks=...)`** → `ReviewContinueAccepted` when a run is queued, or `ReviewFull` when nothing eligible remains (0 checks). **`client.continue_review_and_wait(...)`** → `ReviewFull`. Check what a finished review left open; see [Continuing a review](#continue-a-review).
- **`client.extract(text=...)`** / **`client.extract_file(file=...)`** → `ExtractedClaims` (`out.statements`). Synchronous factual statement extraction. 1 check per uncached call returning at least one statement (`0` when empty or cached; capped at 1,000 calls/account/day). Add `focus=` to narrow the list — see [Steering extract](#steering-extract) — and `locate=True` to keep only statements traced back to your text with `positions`. `extract_file` accepts the same document, image, and audio formats (plus PDF `start_page` / `end_page`). Each attempt waits up to 150s by default.
- **`client.check(items=[...], verifier="fact", ...)`** / **`client.check_and_wait(...)`** → `Check`. Run `fact` or `citation` on 1 to 20 items (`context=`, `exclude_sources=`, `supplied_sources=`, `suggest_edits=`), returning unified `findings[]`. List, poll, stop, or delete checks with **`list_checks`**, **`get_check(check_id)`**, **`cancel_check(check_id)`**, and **`delete_check(check_id)`**.
- **`client.list_certificates(...)`** / **`client.get_certificate(certificate_id)`** → `CertificateListPage` / `Certificate`. List and download Covered Verification warranty certificates held by your account.
- **`client.usage()`** → `Usage`: the account's check balance (`usage.credits.remaining`, wire key `credits`), the per-capability price list (`usage.costs` — `1` check per action), per-capability projections, the daily `extract` counter, and `has_webhook_secret`.
- **Legacy single-capability methods (deprecated, still supported):** **`client.assess(...)`** → `AssessResponse` (1 to 20 claims, sync); **`client.verify(...)`** / **`client.verify_and_wait(...)`** / **`client.wait(...)`** → `TaskAccepted` / `Verification`; **`client.verify_batch(...)`** / **`client.verify_batch_and_wait(...)`** → `BatchAccepted` / `list[BatchItemResult]`; **`client.verifications.{list,iter,get,delete,get_certificate}(...)`** (all API records are private to your account or team); **`client.citecheck(...)`** / **`client.citecheck_and_wait(...)`** / **`get_citecheck`** / **`cancel_citecheck`**.

## Polling without webhooks

`check(..., wait=False)` and `review(...)` return immediately with an id
(`check_id` or `review_id`). You do not need webhooks to get the result — poll
with `get_check` / `wait_for_review`, or use `check_and_wait` /
`review_and_wait`:

```python
import time

started = client.check(items=["Sharks don't get cancer."], verifier="fact", wait=False)
current = started
while current.status in ("queued", "running"):
    time.sleep(max(5, current.poll_after_seconds or 5))
    current = client.get_check(started.check_id)

if current.status == "completed" and current.findings:
    print(current.findings[0].verdict, current.findings[0].confidence)
else:
    print(current.status, current.failure.code if current.failure else "")
```

To check up to 20 statements in one call and wait for all of them, pass
`items=[...]` to `check_and_wait` (or use `on_update=` to stream progress as
polls arrive):

```python
checked = client.check_and_wait(
    items=[
        "Sharks don't get cancer.",
        "The Eiffel Tower is 330m tall.",
    ],
    verifier="fact",
    on_update=lambda c: print(c.status, c.progress.message if c.progress else ""),
)
for f in checked.findings:
    if f.status == "completed":
        print(f.statement, "->", f.verdict)
    else:
        print(f.statement, "-> failed:", f.failure.code if f.failure else "unknown")
```

For a full document review, submit with `client.review(draft)` and poll later
with `client.wait_for_review(started.review_id)` (or `client.get_review(started.review_id)`
for a single non-blocking poll).

Prefer **webhooks** for production async flows (no long-lived HTTP connection);
prefer **polling** for scripts, notebooks, and request/response handlers where
blocking is fine.

## Response shape — the unified vocabulary

### `findings[]` on `/review` and `/check`

`review.findings` and `checked.findings` share the 14-field `Finding` (`ReviewFinding`) spine across all six verifiers (`VerifierKind = "fact" | "citation" | "math" | "visual" | "logic" | "reference"`):

| Field | Type | Notes |
|---|---|---|
| `item_id` | `str \| None` | Opaque `itm_...` identifier within the parent review. Pass it in `item_ids` to `continue_review` to retry a failed item that was not charged. |
| `index` | `int` | 0-based index of this finding across the review or check. |
| `verifier` | `str` | `"fact"` \| `"citation"` \| `"math"` \| `"visual"` \| `"logic"` \| `"reference"`. |
| `status` | `str` | `"completed"` \| `"failed"` (`FindingStatus`). |
| `triage` | `str \| None` | Server-classified action bucket: `"fix"`, `"review"`, `"ok"`, or `"not_checked"` (`FindingTriage`). |
| `statement` | `str` | The statement evaluated by the verifier. |
| `positions` | `list[Position] \| None` | Character-offset spans in the submitted document, when located. |
| `verdict` | `str \| None` | **Accuracy verifiers (`fact`, `math`, `visual`, `logic`, `reference`, `AccuracyVerdict`):** `"Accurate"` \| `"Mostly accurate"` \| `"Mixed"` \| `"Mostly inaccurate"` \| `"Inaccurate"` \| `"No Public Record"`.<br>**Citation verifier (`citation`, `CitationVerdict`):** `"Supported"` \| `"Partly supported"` \| `"Contradicted"` \| `"Unsupported"` \| `"Not checked"`. |
| `confidence` | `str \| None` | `"high"` \| `"medium"` \| `"low"` (`None` on `citation` or failed rows). |
| `rationale` | `str \| None` | 1–2 sentence explanation leading with the specific fact, figure, date, or entity. |
| `suggestion` | `Suggestion \| None` | `rewrite` (`str \| None`) and `edits` (`list[SuggestedEditItem]`). |
| `fact` | `FactFindingDetail \| None` | Populated on `verifier == "fact"`: `sources` (`list[TraceSource]`), `sources_researched` (`int \| None`, the count of sources examined during research), `url` (`str \| None`), and owner-only `coverage` (`Coverage \| None`). |
| `citation` | `CitationFindingDetail \| None` | Populated on `verifier == "citation"`: `cited`, `source`, `reason`, `snippet`, `missing_quote`, `registry`, `hint`. |
| `failure` | `FailureBlock \| None` | Populated when `status == "failed"`. |

```python
from lenz_io import AccuracyVerdict

NEEDS_ATTENTION: set[AccuracyVerdict] = {
    "Inaccurate",
    "Mostly inaccurate",
    "Mixed",
    "No Public Record",
}
flagged = [f for f in checked.findings if f.triage in ("fix", "review")]
```

### Legacy claim-shaped responses (`/verify`, `/assess`, `/verifications`)

Legacy single-capability claim endpoints share these top-level fields and keep the `'True'` .. `'False'` wire enum:

| Field | Type | Notes |
|-------|------|-------|
| `claim` | `str` | The framed claim text. |
| `verdict` | `str` | `"True"` \| `"Mostly True"` \| `"Mixed"` \| `"Mostly False"` \| `"False"`; `"No Public Record"` when no public record settles the claim. (A failed `assess` row reads `"Error"` under `legacy_aliases=True`; read `status == "failed"` and `failure` instead.) |
| `confidence` | `str` | Categorical: `"high"` \| `"medium"` \| `"low"`. |
| `lenz_score` | `int \| None` | Integer 1–10 (`verify` and list endpoints; `assess` omits it); `None` on `"No Public Record"`. |
| `url` | `str \| None` | Address of the full report page on lenz.io (`/workbench/<id>`, or `/c/<id>` on legacy payloads), or `None` when unavailable. |

Exported `Literal` aliases cover both surfaces: `FindingVerdict`, `AccuracyVerdict`, `CitationVerdict`, `VerifierKind`, and `FindingStatus` for `findings[]`, plus `Verdict`, `VerificationVerdict`, `VerdictLabel`, `Confidence`, and `Depth` (`"standard"` or `"low"`) for legacy claim models. The model fields themselves stay `str` so forward additions read cleanly.

### "No Public Record"

A fact check that finds no public record settling the statement **completes**
with `verdict == "No Public Record"` and a `confidence` (`triage == "review"`).
It is not a failure, so `check_and_wait` and `review_and_wait` return it instead
of raising:

```python
checked = client.check_and_wait(
    items=["The company opened a second office in Lisbon last spring."],
    verifier="fact",
)
f = checked.findings[0]
if f.verdict == "No Public Record":
    print("Nothing public to check this against:", f.rationale)
else:
    print(f.verdict, f.confidence)
```

A fact check whose reviewers did not reach an answer is not a `No Public Record`
finding: it is a failed finding, free, with `failure.code == "upstream_unavailable"`
and `failure.retryable == True`. (On legacy `Verification` objects,
`Verification.is_no_public_record` and `Verification.has_score` reflect the
same state.)

### Field names: the current names, and the deprecated 2.x ones

The API's current response shape gives each field one name across every
endpoint. Since 3.0 the SDK asks for it (`X-Lenz-API-Version: 2026-10-11`) and
reads only that shape from its own calls (webhooks of both shapes are still
parsed). The current names are attributes already. The 2.x names are
**deprecated** and still work, with the value they had in 2.x (except the few
values the API no longer sends, listed under "What reads differently" in the
[changelog](CHANGELOG.md)); they will be removed in a future major release.
Move to the current names when convenient:

| Read this | Instead of (deprecated, still works) |
|---|---|
| `ExtractedClaims.statements` (each `.statement`, `.positions`) | `claims`, `claim`, `identified_claims`, `locations` |
| `ReviewFull.findings` and `ReviewFull.unchecked` | `issues`, `claims`, `citations`, `citation_issues`, `more_claims`, `more_citations` |
| `UncheckedItem.item_id`, passed in `item_ids` to `continue_review` | `UncheckedItem.index`, passed as `review_index` to `check` with `review_id` |
| `AssessClaim.status` (`"completed"` / `"failed"`) and `.failure` | `verdict == "Error"`, `error_code`, `hint` |
| `AssessClaim.more_claims`, `ReviewAssessment.more_claims` | `identified_claims` |
| `AssessResponse.status` and `.failure` | `error`, `error_code` |
| `TaskStatus.failure` (`code`, `detail`, `hint`, `failure_class`, `retryable`, `docs_url`) | `error`, `failure_reason`, `failure_detail` and the flat fields |
| `TaskAccepted.claim`, `BatchItemResult.claim`, `CandidateClaim.claim` | `claim_text`, `text` |
| `Verification.completed_at` | `modified_at` |
| `ReviewSummary.claim_limit_exceeded`, `citation_limit_exceeded` | `claim_limit_reached`, `citation_limit_reached` |
| `FailureBlock.code`, `.detail` | `failure_reason` |
| `Usage.credits` and `Usage.costs` | the `verify` / `assess` blocks, `quota_resets_at` (`ask` retired in 4.0) |

"Nothing checkable" is `no_checkable_claim` in the current names; the 2.x
fields keep their own spelling (`not_a_claim`, `no_claim`). The current names
are read-only properties. The full list, with the aliases that have no
replacement, is in the [changelog](CHANGELOG.md).

**What `model_dump()` and `--json` return.** Not the response body as sent:
a model's `model_dump()` (and the CLI's `--json`, which prints it) holds the
2.x-compatible fields, computed from the response, plus the current-shape
keys the server sent (`failure`, `more_claims`, `claims`, `completed_at`, ...).
The body exactly as sent is `.raw` on a result (below), `exc.body` on an
error and `event.raw` on a webhook event.

**The body as received: `.raw`** (since 3.2). Every result model has a `raw`
property: the JSON object it was read from, exactly as received, as plain
dicts and lists (a deep copy: changing it changes nothing). No 2.x alias,
default or rewritten value is in it, whatever `legacy_aliases` is. Nested
results hold their own part of the body:

```python
out = client.check_and_wait(items=["A.", "B."], verifier="fact")
out.raw  # {"check_id": ..., "findings": [...], ...} as sent
out.findings[0].raw  # that finding's object
checked = client.get_check(out.check_id)
checked.raw  # the polled check object
```

Covered: every result a call returns and every model nested in one
(`TaskStatus.result`, `AssessResponse.claims`, `ReviewFull.claims` /
`issues` / `citations`, ...). A webhook's payload as received is
`event.raw`; the models `parse_webhook` builds from it (`event.verification`,
...) hold the object the SDK built them from, which can leave out a `null`
the payload carried. A
`ReviewStarted` / `CitecheckStarted` that a 409 naming the job settled (see
[Idempotency](#idempotency)) holds that 409's body. `BatchItemResult` is built
by the SDK, so its `raw` is `None` (its `verification.raw` and
`status_detail.raw` are the bodies it was built from). A model built with
keyword arguments has `None`; `Model.model_validate(data)` sets it. `raw` is
the object the model was read from, not a copy taken then (a copy would cost
every read, used or not); each access returns a new copy. A client's reads
hand the model a freshly parsed body, so nothing else holds it; when you
validate a dict of your own, changing that dict in place changes what `raw`
returns.

**The answer's status and headers: `.http_status` and `.headers`** (since
3.2). The result a call returns also carries the HTTP status of the answer it
was read from (`200`, or `202` for a receipt such as `TaskAccepted`,
`BatchAccepted`, `ReviewStarted`, `ReviewContinueAccepted` or `CitecheckStarted`) and its headers, as
the same read-only, case-insensitive mapping errors carry (`exc.headers`):

```python
started = client.review("The Eiffel Tower is in Paris. It opened in 1889.")
print(started.http_status)  # 202
print(started.headers.get("location"))  # where to read the review
print(started.headers.get("retry-after"))  # None when it states no wait
print(started.headers.get("x-request-id"))  # quote it to support
```

Use `.get()`: which headers an answer carries depends on the endpoint (a
review's or citation check's receipt names its `Location`; a `verify`
receipt does not).

**The `Result` type** (since 3.2). Every call that returns a result read from
one answer returns a subclass of `lenz_io.Result`, on which `http_status` is
an `int` and `headers` a `lenz_io.errors.ResponseHeaders`, never `None`, so
code handling any call's result can be typed once, with no check:

```python
from lenz_io import Result


def log_answer(result: Result) -> None:
    print(result.http_status, result.headers.get("x-request-id"))


log_answer(client.check(items=["Water boils at 100 C at sea level."], verifier="fact"))
log_answer(client.review("The Eiffel Tower is in Paris."))
```

The calls are annotated with these subclasses: `Check`, `CheckListPage`,
`ReviewStarted`, `ReviewContinueAccepted`, `ReviewFull`, `ReviewIssues`, `ReviewList`, `ReviewExport`,
`ExtractedClaims`, `CertificateListPage`, `Certificate`, `Usage`, and legacy
`AssessResponse`, `TaskStatus`, `BatchAccepted`, `CancelResult`,
`CitecheckStarted`, `Citecheck`, and `VerificationList`. Two
models are also nested in other results, so the calls returning them at the
top level return a subclass of their own: `verify` returns a
`TaskAcceptedResult` (a `TaskAccepted`) and `verifications.get` a
`VerificationResult` (a `Verification`). Each compares equal to the base
model read from the same body (`client.verifications.get(v) ==
status.result`), and `isinstance(r, Verification)` holds, but
`type(r) is Verification` no longer does. A `Result` not read from an answer
(one you validate yourself, a webhook's `review` or `citecheck`) has
`http_status` `0` and empty `headers`.

Only the top-level result has them: a model nested in it (`TaskStatus.result`,
an `AssessResponse.claims` row, the items an `iter()` yields, each of which
sits in a page, ...) and a result the SDK builds (`BatchItemResult`) are not
`Result`s and have `None` for both. A result a wait helper returns carries its
last poll's (`review_and_wait`, `continue_review_and_wait`, `citecheck_and_wait`); `verify_and_wait`
returns the poll's nested `result`, a plain `Verification` with `None`. Like
`raw`, they are not part of `model_dump()` or `--json`.

### Suggested edits and rewrites (`suggestion`)

Pass `suggest_edits=True` on `review`, `review_file`, or `check` to populate
`finding.suggestion` (`rewrite`, plus character-offset `edits` on document
reviews and review-linked checks) whenever the evidence establishes a
correction (not emitted for `verifier="citation"`):

```python
checked = client.check_and_wait(
    items=["The Eiffel Tower is in Berlin."],
    verifier="fact",
    suggest_edits=True,
)
f = checked.findings[0]
if f.suggestion and f.suggestion.rewrite is not None:
    print(f.suggestion.rewrite)  # the rewritten sentence
```

- **It has not been verified itself.** Before using it, review it or run it
  through `client.check_and_wait(...)`.
- **`None` for an accurate statement**, or when no correction is established.
- Legacy `Verification` objects expose `v.suggested_rewrite`; legacy `assess`
  rows accept `suggest_rewrite=True`.

### The warranty (`coverage`)

Qualifying fact verdicts on paid Pro and Scale plans carry a contractual
warranty from Lenz (full eligibility and conditions at
[lenz.io/warranty](https://lenz.io/warranty)). Both adaptive Stage-1 fact checks
and full four-stage investigations can issue certificates (`depth` is no longer
an exclusion; kept in `CoverageReason` for historical records only).

On `/check` and `/review`, owner-only warranty status is attached to each
completed `fact` finding at `finding.fact.coverage` (`POST /check`,
`GET /checks/{id}`, `GET /reviews/{id}`, and the `review.completed` webhook;
`None` for non-owners, failed findings, and `citation` / `math` / `visual` /
`logic` / `reference` findings). Legacy `Verification` objects carry the same block on
`v.coverage`:

```python
checked = client.check_and_wait(items=["Voyager 1 launched in 1977."], verifier="fact")
cov = checked.findings[0].fact.coverage if checked.findings[0].fact else None

if cov is None:
    ...  # non-owner read, failed finding, or warranty not active
elif cov.status == "covered" and cov.certificate_id:
    print(cov.certificate_url)  # signed certificate + qualified timestamp
    # cert.leaf / cert.signature / cert.anchors let you check the record
    # offline without Lenz, using cert.verifier_url and cert.keys_url.
else:
    print(cov.reasons)  # e.g. ["plan"] or ["verdict"]
```

Download the signed certificate JSON by ID via
`client.get_certificate(cov.certificate_id)` or list all certificates held by
your account via `client.list_certificates()` (legacy verifications also
support `client.verifications.get_certificate(v.verification_id)`).

Four things worth getting right:

- **`coverage is None` and `status == "uncovered"` are different facts.** The
  first means the call is not an owner read of a completed fact check (or Lenz
  is not operating the warranty); the second means it is, and this verdict did
  not qualify (`reasons` explains why).
- **The money fields are three, not two.** `currency` is ISO 4217, and `cap` /
  `aggregate` are integers in **major units** — `cap=10000` means ten
  thousand, not a hundred (see [lenz.io/warranty](https://lenz.io/warranty) for
  when cover applies and what is excluded). Read `currency`; do not assume EUR.
- **A 404 from `get_certificate()` does not mean "not covered"** — check
  `coverage.status` for that.
- **`reasons == ["account"]` means the account turned certificates off.** An
  account on Pro or Scale can switch them off on the
  [API credentials page](https://lenz.io/api-credentials); checks submitted
  from then on carry no certificate. A check that already carries a
  certificate keeps it.

### Retention

By default reviews and checks stay available for as long as the account exists.
An account on Pro or Scale can set a retention period on the
[API credentials page](https://lenz.io/api-credentials). Once a record is older
than that period, reading it raises `LenzGoneError` (HTTP 410,
`code == "purged"`, with `purged_at`). Any warranty certificate issued for it
stays available from `client.get_certificate(certificate_id)` and
`client.list_certificates()`.

```python
from lenz_io import LenzGoneError

try:
    review = client.get_review("a1b2c3d4")
except LenzGoneError as exc:
    print(exc.purged_at)  # "2026-10-25T10:00:00+00:00"
```

### Webhooks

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

# In your web handler:
event = webhooks.parse(raw_body=request.body, headers=request.headers)
if isinstance(event, (ReviewEvent, ReviewContinuationEvent)) and event.review and not already_seen(event.event_id):
    # After a continuation, event.review is the whole review: earlier findings plus the new ones.
    for f in event.review.findings:
        if f.triage in ("fix", "review"):
            flag(f.statement, f.verdict, f.suggestion.rewrite if f.suggestion else None)
elif isinstance(event, CheckEvent) and event.check and not already_seen(event.event_id):
    for f in event.check.findings:
        if f.triage in ("fix", "review"):
            flag(f.statement, f.verdict, f.suggestion.rewrite if f.suggestion else None)
elif isinstance(event, CertificateTimestamped):
    # The qualified timestamp landed; cover is in force. Safe to publish now.
    publish(event.certificate_id, certificate=event.coverage.get("certificate_url"))
elif isinstance(event, CertificateWithdrawn):
    # A warranted verdict was withdrawn; cover ends for subsequent publication.
    handle_withdrawal(event.certificate_id)
```

If you're on Python 3.10+ a `match` statement reads even cleaner — events are
plain dataclasses, so structural pattern matching works.

**If you rely on the warranty, publish on `CertificateTimestamped`, not on
`review.completed` or `check.completed`.** Cover requires the certificate's
qualified timestamp to precede what you publish or send, so a pipeline keyed on
`completed` races the anchor and can put the statement out before cover exists.
`CertificateTimestamped` and `CertificateWithdrawn` carry `coverage` instead of
a review or check body, plus `event.certificate_id`, `event.review_id`, and
`event.check_id`.

A review sends `review.completed`, `review.failed`, or `review.cancelled`,
parsed as `ReviewEvent` with the final review on `event.review`. A continuation
sends `review.continuation.completed`, `review.continuation.failed`, or
`review.continuation.cancelled`, parsed as `ReviewContinuationEvent`
(`ReviewContinuationWebhookPayload`) with `event_id`, `review_id`, `run_id`,
`status`, `continuation`, and the updated `review`. An async
`/check` call sends `check.completed`, `check.failed`, or `check.cancelled`,
parsed as `CheckEvent` (`CheckWebhookPayload`) with the final `Check` on
`event.check`. Deduplicate on `event.event_id`: it is the same on every retry
of one delivery. Fact checks inside a review send no separate `check.*` events
of their own, and events this SDK version does not recognize parse as a plain
`WebhookEvent`: ignore them. (Legacy `VerificationCompleted`,
`VerificationFailed`, `VerificationCancelled`, `VerificationNeedsInput`, and
`CitecheckEvent` remain supported for existing integrations.)

`parse_webhook(body)` parses a body whose signature you have already checked
(or one you stored) into the same events.

Signature verification is HMAC-SHA256 over the raw body; the SDK does it for
you and rejects tampered or replayed payloads.

See [`examples/core/fastapi_webhook.py`](examples/core/fastapi_webhook.py)
for a runnable FastAPI receiver, and [`examples/core/check_statements.py`](examples/core/check_statements.py)
or [`examples/core/verify_llm_output.py`](examples/core/verify_llm_output.py)
for statement extraction and checking.

<a id="credits"></a>
## Checks

One pool of checks per account funds every billable action (`1` action = `1`
check):

| Action | Checks |
|---|---|
| `fact` (`check` / `check_and_wait` with `verifier="fact"`, `review` fact findings) | **1** per statement, whether or not an issue is found; deeper four-stage investigations inside `/review` and `/check` are prepaid (`0` extra checks); cached answers and failed rows cost `0` |
| `citation` (`check` / `check_and_wait` with `verifier="citation"`, `review` citation findings, legacy `citecheck`) | **1** per checked citation, whether or not an issue is found; unreadable or unchecked sources, cached judgments and failed rows cost `0` |
| `math`, `visual`, `logic`, `reference` (inside `review` / `review_file`) | **0** extra when clean (pass silently, no finding emitted); **1** per surfaced issue (`triage` in `("fix", "review")`). A clean review with no other checks charged costs **1**. `visual` runs on figures in uploaded `.docx` / `.pdf` files and `reference` checks internal cross-references |
| `continue_review` / `continue_review_and_wait` | The rates above, for the items the continuation checks (`review.continuation.credits` reports them); **0** when nothing eligible remains |
| `math`, `logic` on standalone `check` / `check_and_wait` (deprecated) | **1** per item, whether or not an issue is found; cached answers and failed rows cost `0` |
| `extract` / `extract_file` (standalone) | **1** per uncached call returning at least one statement (`0` when `statements` is empty or cached; bounded by `1,000` calls/account/day; extraction inside `/review` has no separate extraction fee) |
| `verify` / `assess` (legacy) | **1** per claim (`depth="standard"` and `depth="low"` both cost `1` check); failed rows cost `0` |

For backwards compatibility, JSON wire fields retain their `credits` key names
(`credits.charged`, `usage.credits.remaining`, `usage.credits.extra`,
`usage.costs`):

```python
u = client.usage()
print(u.credits.remaining, "checks")  # the balance — the authoritative number (wire key `credits`)
print(u.costs["fact"], "check per fact check")  # 1
print(u.credits.extra, "non-expiring checks")  # signup grants + top-ups
```

The `verify` and `assess` blocks on `Usage` are deprecated (kept for 2.x
callers; `Usage.ask` is no longer synthesized following the 4.0 removal of
`/ask`) **projections** of that single balance, not separate allowances;
`u.cost_options` is `{}` on API version `2026-10-11` (kept on the model only for
`2026-05-13` compatibility). `credits.extra` holds non-expiring checks from
grants and top-ups (`credits.bonus` and `capability.credits` are deprecated
aliases that emit a `DeprecationWarning` on read).

**Per-account verdict cache.** Fact verdicts are cached strictly per account for
**24 hours** by default (**1 hour** for time-sensitive statements). Cache hits
within your own account cost `0` checks across `/check`, `/review`, `/verify`,
and `/assess` — except when a cached verdict issues a new warranty certificate
on a qualifying business plan (`1` check).

## Errors

Every error subclass is typed and carries a `request_id` you can quote on
support tickets:

```python
from lenz_io import (
    LenzAuthError,
    LenzConnectionError,
    LenzNotFoundError,
    LenzQuotaExceededError,
    LenzRateLimitError,
    LenzUpstreamUnavailableError,
    LenzValidationError,
)

try:
    client.check_and_wait(items=["..."], verifier="fact")
except LenzQuotaExceededError as exc:
    # HTTP 402. Out of checks — retrying will not clear it.
    print(exc.remaining)  # 0 checks left for this capability, or None
    print(exc.credit_balance)  # 0 — checks left in the pool (wire key `credits_remaining`), or None
    print(exc.cost)  # 1 — checks this call would have taken, or None
    print(exc.resets_at)  # "2027-01-01T00:00:00+00:00", or None
    print(exc.upgrade_url)  # https://lenz.io/plans
except LenzAuthError as exc:
    print(exc)
    # Unauthorized
    #   Cause:  Invalid api key
    #   Fix:    Your credential is missing, invalid or expired. Check the key you passed, or get a new one at https://lenz.io/api-credentials.
    #   Docs:   https://lenz.io/docs/auth
    #   Request ID: req_abc123
except LenzRateLimitError as exc:
    # Waits up to 60s are already retried for you, so reaching here means
    # either the ladder ran out or the wait is long. Don't sleep it — the
    # /extract daily cap can be hours away.
    schedule_retry_in(exc.retry_after)
except LenzValidationError as exc:
    for field_err in exc.errors:
        print(field_err["loc"], field_err["msg"])
except LenzUpstreamUnavailableError as exc:
    # HTTP 503, code "upstream_unavailable" (model/search providers
    # exhausted) or "capacity" (submissions shed at the door). Nothing was
    # charged. Waits up to 60s are already slept through by the automatic
    # retry ladder; reaching here means the server stated a longer one.
    schedule_retry_in(exc.retry_after)  # typically 90-120s
except LenzNotFoundError as exc:
    # HTTP 404. The id (or key) the request names finds nothing: retrying
    # will not change that. A LenzError, as in 2.x.
    print(exc.fix)
except LenzConnectionError as exc:
    # No answer at all, after the SDK's own retries: the network, DNS, TLS,
    # or (LenzRequestTimeoutError, a subclass) one request's timeout. A
    # LenzAPIError, as in 2.x; exc.__cause__ is the httpx exception. The
    # request may have reached the server: resend with the SAME key
    # (idempotency_key=exc.idempotency_key), never as a plain new call.
    schedule_retry_in(30)
```

**`retryable`** (since 3.0, on every error): whether sending the same request
again can succeed. `True` for a connection failure, a request timeout, a 429,
a 5xx and a 409 that means "not yet" (`idempotency_conflict`: the first
request with that key is still running; `verification_not_ready`); `False`
for any other 4xx and a version error; `None` when there was no HTTP status
(a missing key, a `*_and_wait` timeout). A failed verification, review or
citation check carries the server's own value (`None` when it sent none).

### One failure vocabulary

On the `2026-10-11` shape (the one this SDK sends), a failed `assess` row, a
failed review or citation check, a review's or citation check's failed rows and
the HTTP bodies of `/assess` and `/extract` name their failure with the same
`code` set: `no_checkable_claim`, `page_unreadable`, `upstream_unavailable`,
`internal`, `cancelled`, `no_citations` and `insufficient_credits`. `detail` says
the cause in a sentence (out of time, no row could be assessed, the reviewers did
not reach an answer); `failure_class` and `retryable` say whether sending it
again can help. Branch on `retryable` for that, and on the input codes
(`no_checkable_claim`, `page_unreadable`, `no_citations`) for what to tell the
person; fall through on a code you do not know.

| Where it used to read | It reads now |
|---|---|
| `timeout` (an `assess` row, a review's assessment, a citation row) | `upstream_unavailable`, retryable |
| `framing_failed` (an `assess` row, or its single-claim 502) | `internal`, not retryable |
| `assessment_failed` (a review) | `upstream_unavailable` when every row ran out of time or a provider failed, else `internal` |
| `citation_check_failed` | `internal` |
| `invalid_input` on a review of a link | `page_unreadable` |
| `extraction_failed` (the 502 of `/extract`, and of its unreadable link) | `internal` (502); an unreadable link is a 422 `page_unreadable` |

The deprecated `AssessClaim.error_code` and `ReviewAssessment.error_code` carry
the same code. A server still on the `2026-05-13` shape keeps the old codes,
and this SDK refuses to read its successful answers (`LenzApiVersionError`).

**`/extract` and an unreadable link.** When `text` is one URL and the page
behind it cannot be read (a login wall, a missing page, too little text), the
call raises `LenzValidationError` (HTTP 422) with `code == "page_unreadable"`,
`retryable` false and `fix == "Paste the page's text instead."`. The same link
gives the same answer, so the SDK does not resend it. A page that could not be
reached right now stays a 503 `upstream_unavailable`. Work that failed on our
side is a 502 with `code == "internal"`.

**The transport stops on a 5xx that will not change.** The SDK retries a 5xx
with its backoff, except an answer in the `2026-10-11` shape that says sending
it again cannot succeed: a body with `retryable: false` or the code `internal`.
That raises on the first answer, with `retryable` false and a `fix` that says
so. A 5xx from a gateway or in another API version, and the generic 500, keep
their retries.

**`idempotency_key`** (since 3.0, on every error): the `Idempotency-Key` the
failed call sent, or `None` when it sent none. A resend is safe only with the
same key: pass `idempotency_key=exc.idempotency_key` back, and the server
replays the first answer (or reports the first request still running)
instead of running it again. A plain new call sends a new key, and can run
(and charge) the work twice.

```python
from lenz_io import LenzError

try:
    client.check(items=["..."], verifier="fact")
except LenzError as exc:
    if exc.retryable:
        # Later, the same request with the same key:
        # client.check(items=["..."], verifier="fact", idempotency_key=exc.idempotency_key)
        schedule_retry_in(getattr(exc, "retry_after", None) or 30)
    else:
        raise
```

Local argument mistakes (an empty id, two exclusive arguments, a blank claim,
a bad `page_size`, `timeout`, `max_retries`, `extra_headers` or `user_agent`)
raise `LenzUsageError` before anything is sent (since 3.2). It is a
`ValueError`, which 3.1 raised, and deliberately not a `LenzError`: an
`except LenzError` that handles API answers never catches a bug in the call.
A blank input or an empty list is refused with the sentence the API's 422
gives for the same request (`str(exc)`, table below); "blank" is what
`str.strip()` removes, the API's rule. When both `claim=` and `text=` are
given, the one with content is sent.

`LenzUsageError` carries `code` (what is wrong, typed `lenz_io.UsageErrorCode`;
`lenz_io.USAGE_ERROR_CODES` lists them) and `param` (the argument at fault, or
`None`): branch on these, never on the message. They are local codes, set by
the SDK before anything is sent, so they are the same whatever
`legacy_aliases` is (a blank claim is `blank_input` and a blank list item
`blank_item` in both modes; the server's `code` on an error answer is `exc.code`
of a `LenzError`, a different thing). The codes are the Node SDK's, string for
string:

| `code` | When | `param`, e.g. |
|---|---|---|
| `blank_input` | a blank claim or text (`verify`, `assess`, `review`, `citecheck` with neither text nor pairs) | `"claim"`, `"text"` |
| `blank_item` | a blank item in an `assess(claims=[...])` list | `"claims[2]"` |
| `empty_list` | an empty list (`assess(claims=[])`), or a `select` list that is empty or all blank | `"claims"`, `"texts"` |
| `invalid_page_size` | `page_size` outside 1 to 100 | `"page_size"` |
| `invalid_page` | an iterator's `page` below 1 | `"page"` |
| `invalid_id` | an id that cannot name anything: empty, `.`, `..`, a lone surrogate | `"check_id"`, `"review_id"`, `"task_id"`, `"verification_id"`, `"citecheck_id"` |
| `invalid_header` | `extra_headers` (a reserved or malformed header) or `user_agent` | `"extra_headers"`, `"user_agent"` |
| `invalid_option` | a client or `with_options` option, or a call's `timeout` / `max_retries` | `"timeout"`, `"max_retries"`, `"api_key"`, `"legacy_aliases"` |
| `conflicting_input` | two arguments that exclude each other | `"claims"`, `"text"`, `"max_citations"` |
| `invalid_argument` | anything else (an `assess` list item that is not a string, ...) | `"claims[0]"`, `"view"`, `"sort"`, `"verdicts"` |

For the codes that mirror the API's (`blank_input`, `blank_item`,
`empty_list`), the message is the API's own sentence (its `2026-10-11` 422
`detail`) for the request the SDK would have sent. With the default
`legacy_aliases=True` a 422 the API itself sends is read with its 2.x wording
on some endpoints (`select`'s reads `texts is required and must be
non-empty.`), so the two can differ there:

| Call | `code` | Message |
|---|---|---|
| `verify("")`, `verify_and_wait("")`, `assess("")` | `blank_input` | `claim is required.` |
| `assess(claims=[])` | `empty_list` | `claim: Field required` (the API reads an empty list as no input) |
| `assess(claims=["A.", " "])` | `blank_item` | `claims[1] is blank.` |
| `select(task_id, claims=[])`, or every item blank (a list or a tuple) | `empty_list` | `claims is required.` |
| `review("")`, `review_and_wait("")` | `blank_input` | `text: send the draft, or one public http(s) URL.` |
| `citecheck("")` (no pairs) | `blank_input` | `payload: Value error, send exactly one of text and pairs` |

The other codes carry the SDK's own message. The rule: the SDK refuses locally
only what the API would refuse, in the API's words. So `select` sends a list
with some blank items as it is (the API drops them) and refuses only an empty
or all-blank list (`param` names the list the API would read). Given both
`claims=` and `texts=` (the alias), the SDK sends the one the API would read:
`texts` when it has a non-blank item, else `claims`. The message is always the
API's `claims is required.`.

Not every blank input is refused locally: `verify_batch` / `verify_batch_and_wait`
with an empty list or a blank item, and `citecheck(pairs=[])`, are sent, and the
API's 422 answers them (a `LenzValidationError`).

```python
from lenz_io import LenzUsageError

try:
    client.check(items=rows, verifier="fact")
except LenzUsageError as exc:
    if exc.code == "blank_item":
        print(f"{exc.param} is empty")  # items[2] is empty
```

Three authentication errors, all `LenzAuthError`s (so an
`except LenzAuthError` catches each):

| Error | When | `status_code` |
|---|---|---|
| `LenzMissingKeyError` (since 3.2) | no key is configured and the call needs one (`api_key=None` with no `LENZ_API_KEY`, an empty key, a `with_options(api_key=None)` copy); raised before sending | `0` |
| `LenzInvalidKeyError` (since 3.2) | the key cannot be sent (see [Configuration](#configuration)); raised when the client or copy is built | `0` |
| `LenzAuthError` | the server refused the key (401 / 403) | `401` / `403` |

A request that could not be built or sent at all (a `base_url` that is not
http(s), a request httpx refuses to write), or whose answer could not be
decoded, raises `LenzConnectionError` with the httpx error as `__cause__` and
`retryable` `False`, never retried (since 3.2; 3.1 let the httpx error
escape).

**`body` and `code`.** `exc.body` is the parsed JSON body of the error
response exactly as sent (`None` or `{}` when there was none): the source of
truth, every other field is read from it. `exc.code` is the server's
machine-readable code, `""` when there is none. With the default
`legacy_aliases=True` it is the code lenz-io 2.x reported for that endpoint,
which left some codes out (`not_found`, `validation_error`,
`idempotency_conflict` on most endpoints, ...) and renamed a few (a blank
`assess` item reads `blank_item`). A client built with `legacy_aliases=False`
reports exactly the body's `code` (since 3.2): `not_found`,
`idempotency_conflict`, `validation_error`, `blank_input`,
`unsupported_language`, `too_many_items`, `invalid_request`,
`internal_error`, `not_authenticated`, `verification_not_ready`, ... A
`code` that is not a string reads `""`.

**`retry_after`** is the wait the response stated, in whole seconds, as the
SDK parsed it (a value that is not a finite number reads as unstated). Where
it comes from depends on the error:

| Error | `retry_after` read from, first match | Unstated |
|---|---|---|
| `LenzRateLimitError` (429) | the `Retry-After` header, then the body's `reset_in_seconds`, `retry_after_seconds`, `retry_after` | `0` |
| `LenzUpstreamUnavailableError` (503 `upstream_unavailable` / `capacity`) | the body's `retry_after`, then `retry_after_seconds`, then the `Retry-After` header | `None` |
| `LenzAPIError` (any other 5xx) | the `Retry-After` header | `None` |

The SDK's own retry ladder sleeps the `Retry-After` header first, then the
body's wait, whatever the status (up to 60 s; a longer stated wait on a 429
or a typed 503 raises at once with it on `retry_after`).

**`headers`** (since 3.2): the response's headers, a read-only mapping whose
lookups ignore case (`exc.headers["retry-after"]`); empty when there was no
response. **`served_version`** (since 3.2): the `X-Lenz-API-Version` the
response named, or `None`.

**The text of an error.** `str(exc)` is the message, then one indented line
each for what is known:

```
Rate limit exceeded
  Cause:  Rate limit exceeded
  Fix:    Wait Retry-After seconds and retry.
  Docs:   https://lenz.io/docs/errors
  Request ID: req_abc123
```

`exc.message` is the first line alone; `cause`, `fix`, `doc_url` and
`request_id` are the others. The SDK never puts your API key in it; the
message and cause are the server's `detail`, which for a 422 can quote what
you sent.

A `*_and_wait` helper that reaches its own `timeout` raises `LenzTimeoutError`
(`CheckTimeout`, `ReviewTimeout`, `CitecheckTimeout`): the job keeps running server-side, so
read it later by its id rather than resubmitting. A poll answered 401, 403,
404 or 410 (or in another API version) ends the wait at once with that error;
in `verify_batch_and_wait` a 404, a 410 or a version error fails that item only (the
others keep going), while a 401 / 403 raises. A 5xx, a 429 or a network
failure is polled again (a poll whose answer is JSON but not an object, too).
Each poll is bounded by what is left of the
`timeout` (each phase at most the client's own), and no poll starts once it
is spent; `timeout=0` reads each status once, as in 2.x. `CheckFailed`, `CheckTimeout`, `ReviewFailed`, `ReviewTimeout`, `CitecheckFailed` and
`CitecheckTimeout` are also importable as `CheckFailedError`, `CheckTimeoutError`, `ReviewFailedError`,
`ReviewTimeoutError`, `CitecheckFailedError` and `CitecheckTimeoutError` (the
same classes).

`LenzApiVersionError` (a `LenzError`) is raised when a successful response
(status below 400) names an API version other than the one this SDK reads.
Every response carries the version that served it in `X-Lenz-API-Version`;
lenz-io 3.x asks for `2026-10-11` and reads that version's shape only, so an
answer in `2026-05-13` (a server still on the older version, or a reply
replayed from an idempotent request stored before the change) is refused
rather than misread. It carries `served_version` (what the response named),
`expected_version` (`"2026-10-11"`, both since 3.2), `api_version` (the same
as `served_version`), `status_code` and `body` as sent. If it persists,
contact support with the request id; lenz-io 2.x reads both versions. A
response without the header is read as usual, and webhook payloads are never
refused (they are parsed in either shape). Its message names the version:
"The API answered 2026-05-13; this SDK reads 2026-10-11 only."

An **error** response (400 or above) in another version raises its own error,
the one the status and body call for (a `LenzQuotaExceededError` with its
balance, a `LenzRateLimitError` with its `retry_after`, ...), with that
version on `served_version` (since 3.2; 3.0 and 3.1 raised
`LenzApiVersionError` for it, hiding the balance or the wait). Its fields are
read from the body as sent; `exc.body` is the body.

`LenzInvalidResponseError` (a `LenzAPIError`, since 3.2) is raised when a
status below 400 (a 2xx, or a redirect httpx did not follow, such as an HTML
302) carries a body that is not JSON, typically a proxy,
captive portal or load balancer answering in the API's place. It carries the
real `status_code` (`0` stays reserved for a request that got no answer), the
`request_id` if one came back, `body` `None`, `body_text` (the body as text:
its first 1,000 characters, followed by `…` when it was longer) and
`retryable` `None`. It is also a `json.JSONDecodeError`, which is what 3.1 and
earlier raised there, so existing `except json.JSONDecodeError` blocks keep
working. Since 3.2 it is also raised for an empty 2xx body (a 204, a 205 and
`Content-Length: 0` included: 3.1 read those as `{}`; no endpoint answers
without a body), a body that is JSON but not an object (`null`, a list, a
number, a string: every endpoint answers with an object; its message says
"not an object"), and any 3xx, with or without a body (the API never
redirects and httpx does not follow one; the message names the `Location`).
It is also raised for a JSON object with a field of the wrong type
(`{"claims": "x"}`, `{"claims": [42]}`), where earlier releases let pydantic's
`ValidationError` escape (it is the error's `__cause__`): then `body` is the
object as parsed, `body_text` its text, and the message names every field at
fault by its path in the body as sent. Its `fix` suggests upgrading lenz-io:
a newer API may send a shape an older release cannot read. A `null` the SDK
tolerates (see the changelog) is still read as unsent first. Every property a
result reads only when you ask for it (`ExtractedClaims.claims`, a `failure`
on a status, an `assess` response or row, `status`, `more_claims`,
`completed_at`, `claim`, `code`, `detail`, a review summary's counts, ...)
raises the same error on that read for a value of the wrong type (`"failure":
"x"`, `"status": 1`), with the answer's status and headers. Its message names
the field by its path in the model read (a top-level result's `failure`, or
`failure` for an `assess` row's, not `claims[0].failure`), and its `body` is
that model's part of the answer (`row.raw` for a row). Since 3.2 none
reads such a value as not sent (`null` and an absent key still read as not
sent). A `completed` status with no `result` (absent or `null`; the API never
sends one) is a run that ended but cannot be read: `get_status`, `wait` and
`verify_and_wait` raise this error for it, with the answer's status, headers
and body (3.1's waits raised `LenzPipelineError`), and in `verify_batch_and_wait` that item is
`failed` with the poll on `status_detail` and the error on `error`. In a wait
helper, an unreadable poll whose `status` says the run ended (completed,
failed, cancelled, needs input; for a review or a citation check, only a body
carrying that job's id) raises it at once (in `verify_batch_and_wait` only
that item fails, with the error on `BatchItemResult.error`); any other is polled again, and if the wait then times out,
the timeout says the last poll could not be read and carries that answer's
error as `__cause__`.

**Replays of requests made before the switch.** An idempotent request first
sent before lenz.io served `2026-10-11`, and replayed with the same
`Idempotency-Key` afterwards, answers with the stored reply in `2026-05-13`,
which 3.x refuses with `LenzApiVersionError`. Replays are kept for 24 hours
and replies stored since 2026-10-09 are kept in both versions, so in practice
none remain when 3.0 ships. If you meet one, finish that work with lenz-io
2.x; never change the key to get past it, which would run (and charge) the
request a second time.

```python
from lenz_io import LenzApiVersionError

try:
    client.check(items=["The Earth is round."], verifier="fact")
except LenzApiVersionError as exc:
    print(exc.served_version)  # "2026-05-13"
    print(exc.expected_version)  # "2026-10-11"
```

A failed *verification* (as opposed to a failed HTTP call) raises
`LenzPipelineError` from `verify_and_wait` / `wait`. Since 2.8.0 it carries
`failure_class` (closed set: `upstream_unavailable` | `invalid_input` |
`cancelled` | `internal`) and `retryable` — `True` means
a transient provider-side exhaustion where resubmitting the same claim is the
right move; older servers leave it `None`. `failure.code` on a failed
verification is one of `no_checkable_claim` | `upstream_unavailable` |
`internal` | `cancelled` (a server older than the "No Public Record" outcome
sends finer codes and a check that found no sources as a failure; read `code`
as an open string). A verification cancelled elsewhere
(the website's Stop button, another process) raises the same error with
`failure_class == "cancelled"` and `retryable` `False`; `review_and_wait` and
`citecheck_and_wait` do the same with `ReviewFailed` and `CitecheckFailed`.

`LenzQuotaExceededError` is a **sibling** of `LenzAuthError`, not a subclass —
"fix your key" and "top up your account" are different actions. So if you were
catching `LenzAuthError` to handle an empty balance, that branch stops firing;
add a `LenzQuotaExceededError` handler.

## Resuming a check or review

If a `check_and_wait` or `review_and_wait` call exceeds its `timeout` (default
600s) or your process dies mid-poll, the run keeps going server-side. The
timeout exception carries its handle (`check_id` or `review_id`):

```python
from lenz_io import CheckTimeout

try:
    client.check_and_wait(items=["..."], verifier="fact", timeout=30)
except CheckTimeout as exc:
    print("resume later via:", exc.check_id)

# Later (different process / restart) — do a single non-blocking poll:
checked = client.get_check("chk_abc123")
if checked.status == "completed":
    print(checked.result, checked.findings[0].verdict)

# For a review, wait_for_review resumes polling until terminal:
review = client.wait_for_review("rev_abc123")
```

A continuation that outlives its `timeout` keeps running too. Resume that run by
its `run_id`; don't submit it again:

```python
from lenz_io import ReviewTimeout

try:
    review = client.continue_review_and_wait("rev_abc123", timeout=30)
except ReviewTimeout as exc:
    # Read the run once, without waiting:
    review = client.get_review(exc.review_id, run_id=exc.run_id)
    print(review.continuation.status if review.continuation else review.status)

    # Or resume waiting until it ends:
    review = client.wait_for_review(exc.review_id, run_id=exc.run_id)
```

## Stopping a run

A review or check that is still running can be stopped; each answers 200
whatever the state of the run, so losing a race is not an error:

```python
review = client.cancel_review("d6b2bd72")  # the full view, like get_review
print(review.status, review.credits.charged)  # "cancelled", checks charged so far

checked = client.cancel_check("chk_8f1a2c")  # like get_check
print(checked.status, checked.credits.charged if checked.credits else None)
```

- `cancel_review(review_id)` stops the review and every check running inside it.
  It returns the review as it stands (`status == "cancelled"`); a review that
  had already ended is returned unchanged (`completed` or `failed`).
- `cancel_review(review_id, run_id=run_id)` stops only that run: pass a
  continuation's `run_id`, or the `review_id` itself for the original run. A
  delayed retry then never stops a newer continuation. On `AsyncLenz`,
  `continue_review_and_wait(..., cancel_on_abort=True)` makes this call for you
  when the wait is cancelled.
- `cancel_check(check_id)` stops an async `/check` run the same way and returns
  the `Check`.
- `cancel(task_id)` stops a legacy `verify` task and returns a `CancelResult`
  (`cancelled=True` with `status == "cancelled"`, or `cancelled=False` when it
  had already ended). Fact checks running inside a review are cancelled
  **through the review** (`cancel_review`; calling `cancel(task_id)` on one
  raises `LenzError` with `code == "use_review_cancel"`, HTTP 409).
- `cancel_citecheck(citecheck_id)` stops a standalone `citecheck` run the same
  way.
- An unknown id, another account's, or (for `cancel`) a task started in the
  Workbench raises `LenzNotFoundError`.
- A cancelled verification is not charged and saves nothing. A cancelled review,
  check, or citation check is charged only for what it delivered before the
  cancel; the rest is refunded or never charged (`credits.charged` on the result
  reports the checks charged).
- Cancelling twice is safe, so the calls send no `Idempotency-Key`. They are
  retried on a 5xx, a 429 or a dropped connection, like any call that is safe
  to repeat.
- Afterwards `get_review`, `get_check`, `get_status`, and `get_citecheck` return
  the `cancelled` status, and `review_and_wait`, `check_and_wait`, `wait`, and
  `citecheck_and_wait` raise the failed error with `failure_class == "cancelled"`.
  For a cancelled continuation, the status is on `review.continuation.status`
  and `continue_review_and_wait` raises `ReviewFailed`.
  A `webhook_url` receives `review.cancelled`, `review.continuation.cancelled`,
  `check.cancelled`, `verification.cancelled`, or `citecheck.cancelled`.

## Idempotency

Every call that charges or starts work sends an auto-generated
`Idempotency-Key` by default: `review`, `review_file`, `continue_review`, `check`, `extract`,
`extract_file`, `verify`, `verify_batch`, `select`, `assess`, `citecheck`, and
their `*_and_wait` helpers (one random key per call, reused across that call's
own retries), so a network drop after submit doesn't spawn a duplicate or charge
a second time. Override with `idempotency_key="..."` to pin a specific key (it
also makes a retry from another process replay), or `idempotency=False` to opt
out. On every call an empty `idempotency_key=""` sends no key.

The key is never derived from the request, and is random per call: it
protects that call's own retries. Sending the same text again in a new
call is a new request, with a new key, submitted and charged again. Pin
a key when your retry means "the same check, once" — the result
and the charge are then all the first call's:

```python
res = client.check(
    items=["Sharks don't get cancer."],
    verifier="fact",
    idempotency_key="doc-42-stmt-1",
)
print(res.idempotent_replayed)  # True when the final POST was a stored replay
```

**Detecting replays: `.idempotent_replayed`**. `True` when the final `POST`
response carried `Idempotent-Replayed: true` (a stored idempotent replay
returned without starting new work — including when an SDK retry after a
dropped connection or timeout receives the stored replay of the first
attempt's response), and `False` otherwise (including on a 409-settled receipt
where `settled_by_conflict` is `True`). Preserved onto the final polled result
by `*_and_wait` helpers (`review_and_wait`, `review_file_and_wait`,
`continue_review_and_wait`, `check_and_wait`, `citecheck_and_wait`, `verify_and_wait`,
`verify_batch_and_wait`) and `wait(accepted)` (including items from a replayed
`verify_batch()` / `select()` receipt). Not part of `model_dump()`.

A retry that arrives while the first call with that key is still running is
answered 409 `idempotency_conflict`. The SDK sends the same key and body
again inside the same call, after the wait the server states (or its usual
backoff), within the call's retries; if the first call is still running
after them, it raises that `LenzError` with `retryable=True`. It never mints
a second key to get past it.

`review` and `citecheck` differ here: a 409 `idempotency_conflict` that names
the job (`review_id` / `citecheck_id`) means the first submit with that key
created it, so the call returns it as a `ReviewStarted` / `CitecheckStarted`
(`status` `"queued"`, `.raw` the 409's body, `http_status` `409` and
`settled_by_conflict` `True`, since 3.2; a normal 202 receipt has
`settled_by_conflict` `False`) instead of raising or sending again. Read or wait for it by its id as usual.

Every error of a call that sent a key carries
it as `exc.idempotency_key`: resend with that key, never as a plain new call,
which would send a new key and could run (and charge) the work twice.

## Steering extract

`extract` returns every major checkable statement it finds (`out.statements`),
ranked most check-worthy first. On a long document that is often more than you
want to verify. Pass `focus=` to narrow it:

```python
out = client.extract(
    text=pitch_deck,
    focus="market size, growth and competitors",
)
```

A focus can only **select** from the statements the extractor found. It cannot
add a statement, reword one, reorder them, change the output language, or change
what counts as checkable — selection runs over the extracted list, not over your
document, so every statement returned is one an unfocused call would have
returned too, verbatim.

At most 300 characters. A longer focus is rejected with a 422 rather than
truncated, so you never get a subset you did not ask for.

When the document has checkable statements but none fall within your focus,
`status` is `"no_match"` and `statements` is empty (`0` checks charged). The
unfocused list is never substituted — widen the focus and call again.

```python
if out.status == "no_match":
    ...  # nothing in this document matched; broaden the focus
```

A focused call counts as the same single unit toward the daily cap (`1,000`
calls/account/day) as an unfocused one.

On the CLI:

```bash
lenz extract "$(cat deck.txt)" --focus "market size and competitors"
```

### Locating statements in your text

Pass `locate=True` to keep only the statements that can be traced directly back
to your text, and to learn where the text makes each one:

```python
out = client.extract(text=draft, locate=True)
for s in out.statements:
    for pos in s.positions or []:
        print(s.statement, "->", pos.text)
        if pos.start is not None:
            assert draft[pos.start : pos.end] == pos.text
```

A statement found nowhere in the text, or found with a different figure, is left
out; if that leaves no statement, `status` is `"no_checkable_claim"` (`"not_a_claim"`
when `legacy_aliases=True`). Each entry of `statements` has its `positions`
(every place the text makes it, in text order, at least one and at most 10).
Each is a `Position`: `start` and `end` index the text you sent in Unicode code
points, so `text[start:end]` works natively; `end` is exclusive. Both are `None`
when the input was a URL, since the page is not returned; `pos.text` carries the
passage.

`positions` is `None` when `locate` was not set, or when the statements could
not be located — the list is then returned unfiltered. Locating adds a few
seconds. `locate` defaults to off; leave it `None` to use the server default, or
pass `False` to turn it off explicitly.

On the CLI:

```bash
lenz extract "$(cat draft.txt)" --locate
```

### Extracting from document, image, and audio files (.docx, .pdf, .png, .jpg, .webp, .mp3, .m4a, .wav, .ogg, .webm)

Instead of raw text, extract verifiable claims directly from Word documents, PDFs, images, or audio recordings using `client.extract_file()`:

```python
# Pass a file path, pathlib.Path, open binary reader, or raw bytes:
out = client.extract_file("pitch_deck.pdf", focus="market size")
out_audio = client.extract_file("interview.mp3", focus="key announcements")
out_img = client.extract_file("infographic.png")
```

On the CLI:

```bash
lenz extract interview.mp3 --focus "key announcements"
```

## Multi-language output

The Lenz API returns prose fields (statement, rationale, suggested rewrite,
executive summary, and panel reasoning) in any of 39 languages. Pass `language=`
on `review`, `review_file`, `extract`, `extract_file`, `check`, `assess`,
`verify`, or `verify_batch` (and their `*_and_wait` helpers). Verdict labels
stay English regardless of language. Serbian (`sr`) is answered in the Latin
script. On `extract`, `language` and `focus` are independent — a focus written
in any language selects statements emitted in `language`.

```python
checked = client.check_and_wait(
    items=["La Tierra es plana."],
    verifier="fact",
    language="es",  # Spanish output
)
print(checked.findings[0].verdict, checked.language)
# Inaccurate es
```

Supported codes (39): `en` (default), `es`, `de`, `fr`, `it`, `pt`, `nl`, `sv`,
`da`, `no`, `fi`, `bg`, `sr`, `ko`, `pl`, `ru`, `uk`, `hi`, `ar`, `ro`, `el`,
`hu`, `cs`, `sk`, `sl`, `mk`, `hr`, `tr`, `sq`, `lt`, `lv`, `et`, `be`, `ca`,
`eu`, `is`, `ga`, `cy`, `mt`. To ask for another language, contact us at
https://lenz.io/contact.

### Answer in the language of the text

`language="auto"` on `review` / `review_and_wait`, `extract` / `extract_file`,
`check` / `check_and_wait`, `assess`, and `verify` / `verify_and_wait` answers
in the language of the text you submitted (on a review, one language for the
whole draft; on `extract`, for a `text` that is a single URL, the language of
the fetched page). A concrete code always wins, and leaving `language` out still
means English. A short or undetectable text gives English. Legacy `verify_batch`
and `citecheck` take concrete codes rather than `auto`. A review of a draft that
is only a link decides its language once the page is read: until then its
`language` reads `"auto"`, and a page that cannot be read leaves English.

```python
checked = client.check_and_wait(items=["Die Erde ist flach."], verifier="fact", language="auto")
print(checked.findings[0].verdict, checked.language)
# Inaccurate de
```

`extract` reports the language its statements are written in as `language` on
the result (`None` on a replayed response stored before the API sent it). Pass
it on to `check` to keep a chain in one language, rather than sending `auto`
again on short extracted statements:

```python
out = client.extract(text="Die Erde ist flach.", language="auto")
print(out.language)
# de
checked = client.check_and_wait(
    items=[out.statements[0].statement],
    verifier="fact",
    language=out.language or "",
)
```

On `check` with multiple items, one language is chosen for the whole request
when `language="auto"` is passed: the one most items are written in, otherwise
English. For a list that mixes languages, pass a concrete code instead.

## Using Lenz from async code

`AsyncLenz` (since 3.1) is the client for asyncio: the same methods, parameters, defaults,
results and errors as `Lenz`, awaited. It never blocks the event loop.

```python
from lenz_io import AsyncLenz

async with AsyncLenz() as client:  # reads LENZ_API_KEY
    checked = await client.check_and_wait(items=["The Great Wall of China is visible from space."], verifier="fact")
    review = await client.review_and_wait(draft)
    async for item in client.iter_reviews():
        print(item.review_id, item.result)
```

In a web app, create one `AsyncLenz` in the app's lifespan and close it on shutdown. FastAPI
does not cancel a handler when the caller goes away, so a long wait behind a request runs as a
task that you cancel on `request.is_disconnected()`; with `cancel_on_abort=True` that also
stops the job on the server
([full example](https://github.com/lenzhq/lenz-io-python/blob/main/examples/core/fastapi_async.py)):

```python
import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, Response
from lenz_io import AsyncLenz


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with AsyncLenz() as client:
        app.state.lenz = client
        yield


app = FastAPI(lifespan=lifespan)


@app.post("/review", response_model=None)
async def review(text: str, request: Request) -> dict[str, object] | Response:
    client: AsyncLenz = request.app.state.lenz
    wait = asyncio.ensure_future(client.review_and_wait(text, cancel_on_abort=True))
    try:
        while not wait.done():
            await asyncio.wait({wait}, timeout=1)
            if not wait.done() and await request.is_disconnected():
                wait.cancel()  # cancel_on_abort: the review is asked to stop on the server too
                await asyncio.gather(wait, return_exceptions=True)
                return Response(status_code=499)
    finally:
        wait.cancel()  # no-op once it is done; stops it if this handler is cancelled
    result = wait.result()
    return {"result": result.result, "issues": [f.statement for f in result.findings if f.triage in ("fix", "review")]}
```

To check many statements at once, send up to 20 per call (`check_and_wait(items=[...])`),
or fan out with `asyncio.gather` behind a semaphore. A 429 is
retried by the SDK; the semaphore keeps the burst (and the connection pool, 100 connections
by default) in bounds:

```python
limit = asyncio.Semaphore(8)


async def one(statement: str) -> str | None:
    async with limit:
        return (await client.check_and_wait(items=[statement], verifier="fact")).findings[0].verdict


verdicts = await asyncio.gather(*(one(s) for s in statements))
```

`verify_batch_and_wait` polls its items one after another, as the sync client does; to poll
items in parallel, `asyncio.gather(*(client.wait(item) for item in batch.items))`.

**Cancellation.** Cancelling the task that awaits a call (a timeout, a caller that left)
raises `CancelledError` and closes the request in flight. It only stops waiting: the
review, check, verification, or citation check keeps running on the server and is charged as usual if
it completes. Unless the wait was called with `cancel_on_abort=True` (`review_and_wait`,
`review_file_and_wait`, `check_and_wait`, `wait`, `verify_and_wait`, `verify_batch_and_wait`,
`citecheck_and_wait`): then
the SDK also sends the matching `cancel_review` / `cancel_check` / `cancel` / `cancel_citecheck` (one request
per job, at most 5 seconds) and then re-raises the `CancelledError` unchanged. Call
`aclose()` (or leave `async with`) before the event loop ends, so pending cancels go out: a
cancel cut off by the loop closing is logged at WARNING and never sent. A cancelled
verification is not charged; a cancelled review or citation check refunds what it had not
delivered. A cancel that fails, or that loses the race to the end of the job (which is then
charged as usual), is logged at WARNING with the job id. `asyncio.timeout()` and
`asyncio.wait_for()` around a wait are cancellations; the wait's own `timeout=` running out is
not, and never stops the job. `wait(task_id, cancel_on_abort=True)` knows the id up front: a
cancellation already requested when it starts cancels the run without polling. A task
cancelled before it ever runs never enters the call, so nothing is sent.

A submit cancelled after its request left may still have started the job, and a fresh call
would start (and charge) a second one. If you may cancel a submit, pin `idempotency_key=` and
resend with the same key to get the same job back (within 24 hours); to keep the `task_id`
across a cancelled wait, call `verify()` and then `wait()`.

What differs from `Lenz`:

- the methods are coroutines (`iter()` returns an async iterator, `with_options()` stays a
  plain method); close with `await client.aclose()` or `async with` (no `close()`, no `with`);
- `http_client=` takes an `httpx.AsyncClient`;
- `on_progress` / `on_update` may be `async def` (awaited before the next poll);
- the waits take `cancel_on_abort` (above);
- the User-Agent ends `; async)`.

One `AsyncLenz` belongs to one event loop (like the `httpx.AsyncClient` inside it): create it
where it is used, never at import time. asyncio only; trio is not supported. In tests, pass
`http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))` to answer every
request yourself.

For a long check or review you do not need to wait for, pass `webhook_url=...`
to `check(..., wait=False, webhook_url=...)` or `review(..., webhook_url=...)`
and Lenz posts the result when it is done (see [Webhooks](#webhooks)).

On lenz-io 3.0 and earlier (no `AsyncLenz`), run the sync client in a worker thread
(`await asyncio.to_thread(client.assess, claim=claim)`); cancelling such a task does not stop
the call.

## Configuration

```python
Lenz(
    api_key="lenz_...",  # or set LENZ_API_KEY env var
    base_url="https://lenz.io/api/v1",  # override for staging / local
    timeout=30.0,  # seconds per request; also None or an httpx.Timeout
    max_retries=3,
    legacy_aliases=True,  # False: results exactly as the API sent them (since 3.2)
)
```

Request strings are sent as well-formed UTF-8: a lone UTF-16 surrogate (half
of a pair, `"\ud800"`) in a claim, a text or a query value goes out as U+FFFD
(`�`), as the Node SDK sends it, instead of raising `UnicodeEncodeError`.
Valid text is sent unchanged.

`AsyncLenz(...)` takes the same arguments, with an `httpx.AsyncClient` as `http_client=`.

Environment variables:

- `LENZ_API_KEY` — read if `api_key=` is not passed (an explicit `api_key=""` or whitespace is no key and never reads it: calls that need a key raise `LenzMissingKeyError`, a `LenzAuthError`)
- `LENZ_BASE_URL` — read if `base_url=` is not passed

So `api_key=None` (or leaving it out) is for scripts: the key comes from the
environment. A server holding several users' keys builds its client with
`api_key=""` (no key, and `LENZ_API_KEY` is never read) and gives each request
its user's key with `with_options(api_key=...)` (see
[the server section](#using-lenz-io-from-a-server-that-forwards-per-user-credentials)).

ASCII whitespace around a key (space, tab, line breaks, form feed, vertical
tab: a trailing newline read from a file or an environment variable) is
dropped silently, with no warning or error (since 3.2); a BOM or a no-break
space is not. What is left is printable ASCII
without spaces: a key with a space, a line break, another control character
or a non-ASCII character inside it raises `LenzInvalidKeyError` (a
`LenzAuthError`) when the client (or the `with_options` copy) is built, before any request (since 3.2; before, it
failed on every call with an encoding or transport error). The message never
contains the key.

**`http_client=`**: your own `httpx.Client` (`httpx.AsyncClient` for
`AsyncLenz`). Its connection pool, proxies and transport are used as they are,
and it is never closed by the SDK. Since 3.2 a `timeout=` passed next to it is
sent on each request (3.1 ignored it), `30.0` (or `lenz_io.client.DEFAULT_TIMEOUT`)
passed explicitly included; left out, the client's own timeout applies. The client itself is never changed.

An OAuth access token for the Lenz API works wherever the API key goes: pass it as `api_key` or in `LENZ_API_KEY`.

### Results exactly as sent: `legacy_aliases=False`

> **Deprecated (3.3).** The `"Error"` verdict value and the `legacy_aliases`
> compatibility layer (the option, and the deprecated 2.x fields it fills in)
> are deprecated and will be removed in a future major release (4.0). Nothing
> warns at runtime and nothing changes now. Read a failed `assess` row from
> `status == "failed"` and its `failure` block (`failure.code`,
> `failure.retryable`), and build new code with `legacy_aliases=False`.

Since 3.0 the SDK reads the API's `2026-10-11` response shape and, by default,
also fills in every deprecated 2.x field from it, so 2.x code runs unchanged.
`legacy_aliases=False` on the constructor (both clients, since 3.2) turns that off:
results carry exactly what the API sent. Read the current names (`claim`,
`status`, `failure`, `more_claims`, `completed_at`, `claims`, `credits`,
`costs`, ...). The default, `True`, is 3.x behaviour, unchanged.

With `legacy_aliases=False`:

| Model | Field | Default (`True`) | `legacy_aliases=False` |
|---|---|---|---|
| `AssessClaim` (failed row) | `verdict` | `"Error"` | `None`, as sent |
| `AssessClaim` (failed row) | `confidence` | `"low"` | `None`, as sent |
| `AssessClaim` | `error_code`, `hint`, `identified_claims` | from `failure`, `more_claims` | `None`, `None`, `[]` |
| `AssessResponse` | `error`, `error_code` | from `failure` | `None`, `""` |
| `ExtractedClaims` | `status` | `no_checkable_claim` read as `"not_a_claim"` | as sent (`"no_checkable_claim"`) |
| `ExtractedClaims` | `claim`, `identified_claims`, `locations` | from `claims` | `""`, `[]`, `None` |
| `CandidateClaim` (picker / needs-input option) | `text` | from `claim` | `""` |
| `TaskAccepted` | `claim_text` | from `claim` | `""` |
| `TaskStatus` | `error`, `failure_reason`, `failure_class`, `docs_url`, `hint` | from `failure` | `""` unless sent |
| `TaskStatus` | `retryable` | from `failure` | `None` unless sent |
| `TaskStatus` (`cancelled`, no block sent) | `failure` | the 2.x cancelled block | `None` |
| `FailureBlock` (every failure block) | `failure_reason` | from `code` | `""` unless sent |
| `Verification`, `VerificationListItem`, `ReviewVerification` | `modified_at` | from `completed_at` | `None` |
| `ReviewAssessment` | `identified_claims`, `error_code`, `hint` | from `more_claims`, `failure` | `[]`, `None`, `None` |
| `ReviewSummary` | `claim_limit_reached`, `citation_limit_reached` | from the `*_exceeded` fields | `None` |
| `CitecheckSummary` | `citation_limit_reached` | from `citation_limit_exceeded` | `None` |
| `Usage` | `verify`, `assess` | computed from `credits` and `costs` (`ask` reads `0` unless sent) | `None` unless sent |
| `Usage` | `quota_resets_at` | from `credits.resets_at` | `None` |
| `UsageCredits` | `bonus` | from `extra` | `None` unless sent |
| `UsageCapacity` | `credits` | from `bonus` | `None` unless sent |

**A field sent as `null`** (since 3.2). A few optional fields keep a 3.x
type without `None` (`AssessClaim.verdict` / `confidence` / `error_code` /
`hint`, `AssessResponse.error` / `error_code`, `CandidateClaim.text`,
`TaskStatus.reason` / `hint` / `progress` / `claims` /
`docs_url` / `error` / `failure_class` / `failure_reason`, `Usage.verify` /
`ask` / `assess`), and the API may send them as `null` (a stored replay, a
value it has none of). That is read as if the field were not sent: its 3.x
default, or `None` with `legacy_aliases=False`. 3.1 raised pydantic's
`ValidationError` there. A required field sent as `null` still raises.

These keep their 3.x annotations (`str`, `int`, `UsageCapacity`, `Progress`,
`list`), so with `legacy_aliases=False` read them as `... | None`: the numeric
`Usage` aliases, and every field the API can send as `null`
(`AssessClaim.verdict` / `confidence` / `error_code` / `hint`,
`AssessResponse.error` / `error_code`, `CandidateClaim.text`,
`TaskStatus.reason` / `hint` / `progress` / `claims` /
`docs_url` / `error` / `failure_class` / `failure_reason`, `Usage.verify` /
`ask` / `assess`). With the default `legacy_aliases=True` a failed `assess`
row with a `null` verdict reads `verdict == "Error"` and `confidence == "low"`,
as in 2.x. The deprecated attributes still exist on the models.
A field the response leaves out still reads its declared default, as in every
3.x release. `model_dump(exclude_unset=True)` is the body as sent (the
`Usage` aliases that read `None` are not marked set). Errors (classes and
fields) are the same either way, except `exc.code`, which is exactly the
`code` of the response body (since 3.2; see [Errors](#errors)). Webhook
parsing is the same either way, and so is
`BatchItemResult.claim_text`, which the SDK builds itself. Results attached to
an error are results: the `partial` of a `ReviewTimeout` / `CitecheckTimeout`
and the `review` / `citecheck` of a `ReviewFailed` / `CitecheckFailed` are read
with the client's setting, so with `legacy_aliases=False` they carry the body
as sent.

`timeout` must be a number of seconds greater than 0 and at most 2,147,483, `None` (no timeout), an
`httpx.Timeout` or httpx's `(connect, read, write, pool)` tuple; `max_retries` a
whole number, 0 or more. Anything else raises `ValueError` when the client is
built.

### Per-call options

Every method takes three keyword-only request options, for that call only:

```python
client.check(items=["..."], verifier="fact", timeout=20)  # one HTTP attempt, in seconds
client.usage(max_retries=0)  # no retries for this call
client.review("...", extra_headers={"X-Trace-Id": trace})  # added to the request
```

- `timeout`: one HTTP attempt, a number of seconds greater than 0 or an
  `httpx.Timeout`. httpx applies it per phase (connect, read, write, pool), and
  the read limit to each chunk of the answer: it limits inactivity, not the
  whole call, and each retry gets its own.
- `max_retries`: how often a request that failed in a way worth retrying (a
  5xx, a 429, a dropped connection) is sent again: a whole number, 0 or more.
- `extra_headers`: headers added to the request. Names are header tokens and
  values visible ASCII, with spaces and tabs allowed inside but not at either
  end (an empty value is fine); anything else raises `ValueError`. The SDK's own headers are
  refused (`X-Lenz-API-Version`, `Idempotency-Key`, `Authorization`,
  `Content-Type`, `Content-Length`, `Host`, `Transfer-Encoding`): use
  `idempotency_key=` and `api_key=` for the first two. A header with the name
  of a default one (`User-Agent`, `Accept`), in any casing, replaces the
  default instead of being sent next to it.

What each option reaches:

| Methods | `timeout` | `max_retries` | `extra_headers` |
|---|---|---|---|
| Plain calls (`verify`, `review`, `list_reviews`, `get_status`, `cancel`, `usage`, `verifications.*`, ...) | the attempt | the call's retries | every request |
| `extract`, `assess` | the attempt, used as given (so is a copy's; only the client's own is raised to 150 s / 100 s) | the call's retries | every request |
| Waits (`wait`, `verify_and_wait`, `verify_batch_and_wait`, `review_and_wait`, `citecheck_and_wait`) | **how long to wait** (unchanged) | the submit's retries (`wait` has none: each poll is one request) | the submit and every poll |
| `iter_reviews`, `verifications.iter` | each page's attempt | each page's retries | every page |
| `with_options` | the default attempt timeout of the copy (also what each poll of a wait uses, capped by what is left of the wait) | the copy's default for plain calls and submits; never a wait's polls, which are one attempt each | added to every request of the copy |

A bad value raises `ValueError` before anything is sent (for the iterators,
when the iterator is created). Precedence, per option: the call's keyword, then
the copy's (`with_options`), then the client's; headers merge, the call's over
the copy's.

`extract` and `assess` wait at least 150 s and 100 s when the timeout is the
client's own (the constructor's, or the `http_client`'s). A timeout passed to
the call, or set on a copy with `with_options(timeout=...)`, is used as given,
even below that. **An explicit timeout under 100 s (`assess`) or 150 s
(`extract`) can end a call the server is still running, and charging for**:
resend it with the same `idempotency_key` (`exc.idempotency_key`) to get its
answer instead of paying again. (3.1 and earlier raised a copy's timeout to
the minimum too.)

`None` means different things in two places:

| | `None` | not passed |
|---|---|---|
| `timeout=` on a call | the copy's or the client's timeout | the same |
| `with_options(timeout=...)`, `Lenz(timeout=...)` | no timeout | keep the current one (the client default is 30 s) |
| `extra_headers={"X-A": None}` | removes `X-A` added by a copy | — |

For no timeout on one call, pass `timeout=httpx.Timeout(None)`.

### A client with other defaults: `with_options`

`client.with_options(...)` returns a copy with its own defaults, sharing the
connection pool, key and base URL. It is cheap, so you can make one per request
or per job, and the client it was made from does not change:

```python
fast = client.with_options(timeout=10, max_retries=0)
fast.check(items=["..."], verifier="fact")

for job in jobs:
    scoped = client.with_options(extra_headers={"X-Job-Id": job.id})
    scoped.review_and_wait(job.draft)
```

A copy of a copy starts from the copy's options (timeout, retries and
headers), and changes only what it is given. The pool belongs to the
client that created it: `close()` and `with` on a copy do nothing, closing the
original closes the pool for every copy (a copy then raises httpx's
closed-client error), and a client given `http_client=` never closes it. A
copy is as safe to share across threads as the client. The copy is shallow:
attributes a subclass of `Lenz` adds are shared with the client it was made
from.

**One key per copy** (since 3.2). `with_options(api_key=...)` gives the copy
its own key on the same pool, for a server that acts for several users, each
with their own Lenz API key or OAuth access token (`lat_...`):

```python
shared = Lenz(api_key="")  # one pool for the process, no key of its own


def handle(request):
    user = shared.with_options(api_key=request.user_token)
    return user.check_and_wait(items=[request.text], verifier="fact")
```

Any string is sent as given. An empty or whitespace-only key, or `None`, gives
a copy with no key: a call that needs one raises `LenzMissingKeyError` (a `LenzAuthError`) before
anything is sent. A copy never reads `LENZ_API_KEY`, and leaving `api_key` out
keeps the key the copy was made from. Copies with different keys can run at
the same time on one pool (threads, or tasks on `AsyncLenz`). `legacy_aliases`
is set on the constructor only: a copy reads results the way its client does,
and `with_options(legacy_aliases=...)` raises `TypeError`.

## Using lenz-io from a server that forwards per-user credentials

A gateway, an MCP server or any backend that calls Lenz on behalf of its own
users, each with their own Lenz API key or OAuth access token:

```python
from lenz_io import Lenz, LenzError

# One client, one pool, for the process. No key of its own, and
# LENZ_API_KEY is never read.
lenz = Lenz(
    api_key="",
    legacy_aliases=False,  # results and error codes exactly as sent
    max_retries=0,  # you own the retry budget
    user_agent="my-gateway/1.4",
)


def handle(user, text):
    client = lenz.with_options(api_key=user.lenz_token)
    try:
        out = client.check_and_wait(items=[text], verifier="fact")
    except LenzError as exc:
        return {"error": exc.code, "status": exc.status_code, "body": exc.body}
    return out.raw  # the API's JSON object, as received
```

- **Per-user keys**: `with_options(api_key=...)` per request, on the shared
  pool. A copy never reads `LENZ_API_KEY`; an empty key, or `None`, gives a
  copy with no key, and a call that needs one raises `LenzMissingKeyError` (a `LenzAuthError`) before
  sending. ASCII whitespace around a key is dropped silently; a key with a
  space, a control or a non-ASCII character inside it raises
  `LenzInvalidKeyError` (a `LenzAuthError`) there, before sending. Copies with different keys can run
  at once (threads, or tasks on `AsyncLenz`).
- **`legacy_aliases=False`** is a constructor argument only: every copy
  reads like its client. Results carry what the API sent, and `exc.code` is
  the body's `code`.
- **User-Agent**, highest first: a per-call (or copy's)
  `extra_headers={"User-Agent": ...}`, then the constructor's `user_agent=`,
  then the User-Agent your `http_client=` set itself, then the SDK's
  (`lenz-io-python/<version> (...)`).
- **Reserved headers**: `Authorization` (from the key), `Idempotency-Key`
  (`idempotency_key=` / `idempotency=`), `Content-Type` (on a request with a
  body only, since 3.2) and `X-Lenz-API-Version` are set by the SDK, and
  `extra_headers` refuses them (with `Content-Length`, `Host` and
  `Transfer-Encoding`), in any casing.
- **`Accept`**: a client the SDK creates sends `Accept: application/json`. A
  borrowed `http_client=` sends its own default (httpx's is `*/*`) unless you
  set it on that client or pass `extra_headers={"Accept": "application/json"}`.
- **Timeouts**: a timeout on the copy or the call is used as given, also on
  `assess` and `extract` (only the client's own timeout is raised to their
  100 s / 150 s minimum). Below that minimum it can end a call the server is
  still running, and charging for: resend with `exc.idempotency_key` to get
  its answer. A `timeout=` given with `http_client=` is sent on each request.
- **Retries**: `max_retries=0` when your caller has its own deadline or
  retry budget; the SDK then sends each request once. A resend should reuse
  `exc.idempotency_key`.
- **Raw bodies**: `result.raw` is the JSON object a result was read from
  (nested results too; the Node SDK sets it on top-level results only),
  and `result.http_status` / `result.headers` the answer's status and
  headers (top-level results only); `exc.body` is an error's; `exc.headers` its response headers
  (`retry-after`, `x-request-id`, ...), and `exc.retry_after` the parsed wait
  (see [Errors](#errors) for which wins).
- **Errors as text**: `str(exc)` is the message plus `Cause:`, `Fix:`,
  `Docs:` and `Request ID:` lines; the SDK never puts the key in it, but a
  422's text can quote the input. For a structured answer, forward `code`, `status_code`, `retryable`,
  `retry_after` and `request_id` instead.

## Compatibility

- Python 3.10, 3.11, 3.12
- Works in CI/CD (no interactive prompts, no global state)
- Mockable for tests: every HTTP call goes through `httpx`; use `respx` or
  inject your own `httpx.Client` via `Lenz(..., http_client=...)` (an
  `httpx.AsyncClient` for `AsyncLenz`)
- `AsyncLenz`: asyncio (not trio)

## Contributing

```bash
git clone https://github.com/lenzhq/lenz-io-python && cd lenz-io-python
uv sync --extra dev
git config core.hooksPath scripts/hooks   # one-time: enables pre-commit
```

The pre-commit hook mirrors CI exactly (`ruff check`, `ruff format --check`,
`mypy`, `pytest`). Runs ~10s per commit on a warm cache. Skip once with
`git commit --no-verify` when you must.

## Bug reports + feature requests

[github.com/lenzhq/lenz-io-python/issues](https://github.com/lenzhq/lenz-io-python/issues)

For commercial use, volume pricing, or onboarding support,
[get in touch](https://lenz.io/contact).

## License

MIT. See [LICENSE](LICENSE).

## Maintainer

[@lenzhq](https://github.com/lenzhq)
