"""The current response shape gives existing code exactly what 2.x did.

The oracle in ``tests/fixtures/parity/expected/`` was produced by the 2.x code
(see ``tests/parity_generate.py``), from the 2.x-shape responses in
``tests/fixtures/parity/legacy/``. Each response has its current-shape twin in
``tests/fixtures/parity/canonical/`` (the same answer, as the API's current
version sends it).

* A 2.x-shape WEBHOOK payload must produce the frozen output byte for byte:
  the parsed event. (The SDK's own calls no longer read the 2.x response
  shape; webhooks of work submitted by older clients still arrive in it.)
* A current-shape response must produce the same values through every
  attribute 2.x had, the same CLI text, the same ``wait`` outcome and the
  same error, except for the few values the current shape does not carry,
  listed one by one in ``KNOWN_GAPS`` with the reason.

``model_dump()`` and the CLI's ``--json`` show the shape the server sent, so
they are not compared for the current shape.
"""

from __future__ import annotations

import json
import warnings
from typing import Any

import pytest
from parity_observe import FIXTURES, MISSING, _extract_via_client, _model_for, attr_view, load, names, observe

from lenz_io import models
from lenz_io.webhooks import parse_webhook

EXPECTED = FIXTURES / "expected"

# ── What the newer shape cannot reproduce ───────────────────────────────
#
# Each gap is allowed only where the two recorded responses themselves differ
# in the value it comes from: a rule never excuses a difference the SDK made.
# The categories are the ones the Node SDK allows, so the two behave alike:
# the server's sentences (error / failure text), the codes and field errors it
# sends on a 422, `chain_id`, the review / citation-check webhook `task_id`,
# and a row hint the newer shape does not carry. The single entries in
# ``KNOWN_GAPS`` below fall in those categories too, plus one where the two
# recordings number an id differently.

#: An exception's text fields: built from the body's ``detail``.
_MESSAGE_PATHS = ("message", "cause", "friendly_text", "payload_json.error.message")


def _failure(body: dict[str, Any]) -> dict[str, Any]:
    failure = body.get("failure")
    return failure if isinstance(failure, dict) else {}


def _validation_items(body: dict[str, Any]) -> Any:
    detail = body.get("detail")
    return detail if isinstance(detail, list) else body.get("errors", [])


#: What a cancelled task reads differently in the current version: its own
#: status and event (the original said ``failed``), no failure block (the
#: original sent one with ``failure_class`` ``cancelled``; a wait and the
#: failed error rebuild it, which the ``wait`` paths below still hold to the
#: original), and the CLI's own words for it.
_CANCELLED_SENTENCE_PATHS = (
    "dump.error",
    "wait.cause",
    "wait.message",
    "wait.friendly_text",
    "wait.payload_json.error.message",
)


def _cancelled_gap(name: str, path: str) -> str | None:
    last = path.rsplit(".", 1)[-1]
    if path in ("dump.status", "event.status", "event.event", "event.review.status", "event.citecheck.status"):
        return "a cancelled task is its own status in the current version; the original said `failed`"
    top_level_block = path.startswith(("dump.failure.", "event.review.failure.", "event.citecheck.failure."))
    if top_level_block and last in ("docs_url", "failure_class", "failure_reason", "hint", "retryable"):
        return "the current version sends no failure block for a cancelled task"
    if name == "webhook__verification_cancelled.json" and path in (
        "event.type",
        "event.error",
        "event.failure_class",
        "event.retryable",
    ):
        return "`verification.cancelled` is its own event (`VerificationCancelled`), with no failure fields"
    if name == "verify__status_cancelled_live.json" and path in _CANCELLED_SENTENCE_PATHS:
        return "a running task's original sentence was `Pipeline stopped at: cancelled`; the status reads `Cancelled.`"
    return None


#: The lines the CLI prints for a cancelled task's status, in the original
#: shape and now: the rest of the text must be the same.
_CANCELLED_RENDER_LINES = {
    "failed  — Cancelled.": "cancelled",
    "failed  — Pipeline stopped at: cancelled": "cancelled",
    "Failed: cancelled": "Cancelled.",
}


def _cancelled_render_gap(path: str, old: Any, new: Any) -> bool:
    """Whether a `render` text differs only by the line the CLI words anew for
    a cancelled task."""
    if path not in ("render", "render_issues") or not isinstance(old, str) or not isinstance(new, str):
        return False
    lines = [_CANCELLED_RENDER_LINES.get(line, line) for line in old.splitlines()]
    return lines == new.splitlines()


#: What the CLI printed for a debate whose sides say nothing; it now prints none.
_EMPTY_DEBATE_RENDER = ["", "Debate", "  PRO  ", "  CON  "]


def _empty_debate_render_gap(path: str, old: Any, new: Any) -> bool:
    """Whether a `render` text differs only by the empty Debate block the CLI
    no longer prints (``test_the_full_view_omits_the_empty_panel_and_debate``
    pins the new behaviour)."""
    if path not in ("render", "render_issues") or not isinstance(old, str) or not isinstance(new, str):
        return False
    lines = old.splitlines()
    for i in range(len(lines) - len(_EMPTY_DEBATE_RENDER) + 1):
        if lines[i : i + len(_EMPTY_DEBATE_RENDER)] == _EMPTY_DEBATE_RENDER:
            return lines[:i] + lines[i + len(_EMPTY_DEBATE_RENDER) :] == new.splitlines()
    return False


def _strip_ask_hint(text: str) -> str:
    return "\n".join(ln for ln in text.splitlines() if not ln.strip().startswith("ask follow-ups: lenz ask "))


def _ask_hint_render_gap(path: str, old: Any, new: Any) -> bool:
    """Whether a `render` text differs only by the `lenz ask` hint line the CLI
    no longer prints after retiring the `ask` command."""
    if (
        path not in ("render", "render_concise", "render_verification")
        or not isinstance(old, str)
        or not isinstance(new, str)
    ):
        return False
    stripped_old = _strip_ask_hint(old)
    if stripped_old.splitlines() == new.splitlines():
        return True
    return _empty_debate_render_gap(path, stripped_old, new)


def _checks_unit_rename(text: str) -> str:
    """Apply the user-facing ``credits`` -> ``checks`` (and four-stage step
    label) rename to a rendered output frozen from the previous release."""
    import re

    text = re.sub(r"\b(\d+) credits\b", r"\1 checks", text)
    text = re.sub(r"\b1 credit\b", "1 check", text)
    text = text.replace("Credits reset ", "Checks reset ")
    text = text.replace(
        "(free — no credit charge)",
        "(1 check when statements are found; 0 if empty or cached)",
    )
    text = text.replace(
        "The sources were not checked: not enough credits.",
        "The sources were not checked: not enough checks left.",
    )
    text = text.replace("Panel review across models", "Panel review")
    text = text.replace("Weighing both sides", "Working")
    text = text.replace(" · quick check", " · fact check")
    text = text.replace(" · deep check", " · fact check")
    text = text.replace(" deep-checked", " verified")
    text = text.replace("checks \ncharged", "checks charged")
    return text


def _usage_costs_render_gap(name: str, path: str, old: Any, new: Any) -> bool:
    """Whether a `render` text differs only by the retired `Ask:` / `Verify:` /
    `Assess:` rows, `depth "low"` note, or the `credits` -> `checks` / four-stage
    pipeline copy rename."""
    if path not in ("render", "render_issues") or not isinstance(old, str) or not isinstance(new, str):
        return False
    import re

    cleaned_old = re.sub(r"^\s*Ask:.*?\n", "", old, flags=re.MULTILINE)
    cleaned_old = re.sub(r' · \d+ at depth "low"', "", cleaned_old)
    if name.startswith("account__me_usage_"):
        cleaned_old = re.sub(
            r"^(  \d+ credits? left)  \(≈ [^\n]+\)\n  Verify:[^\n]+\n"
            r"  Assess:\s+\d+ left  \(([^)\n]+?) · 1 credit each\)\n",
            r"\1  (\2)\n",
            cleaned_old,
            flags=re.MULTILINE,
        )
    return _checks_unit_rename(cleaned_old) == new


def _domain_entities_render_gap(path: str, old: Any, new: Any) -> bool:
    """Whether a `render` or `render_verification` text differs only by the
    domain / entities line the CLI no longer prints under the claim."""
    if path not in ("render", "render_verification") or not isinstance(old, str) or not isinstance(new, str):
        return False
    old_lines_raw = _strip_ask_hint(old).splitlines()
    for i in range(len(old_lines_raw) - len(_EMPTY_DEBATE_RENDER) + 1):
        if old_lines_raw[i : i + len(_EMPTY_DEBATE_RENDER)] == _EMPTY_DEBATE_RENDER:
            old_lines_raw = old_lines_raw[:i] + old_lines_raw[i + len(_EMPTY_DEBATE_RENDER) :]
            break
    old_lines = [line for line in old_lines_raw if line]
    new_lines = [line for line in new.splitlines() if line]
    if len(old_lines) == len(new_lines) + 1:
        dropped = [line for line in old_lines if line not in new_lines]
        if len(dropped) == 1:
            return [line for line in old_lines if line != dropped[0]] == new_lines
    return False


_STAGE_RENAMES = {
    "Assessment failed:": "Check failed:",
    "Quick check failed:": "Check failed:",
    "Deep check failed:": "Verification failed:",
}


def _in_plain_words(text: str) -> str:
    """The CLI's lines about a check that failed or was not run, with the
    sentence set aside: it now prints the failure's own `detail` (else its
    hint) where it printed a hint or a code, names assessment failures "Check"
    and escalated verification failures "Verification", and says why a claim
    was not verified in words instead of ``(cap)``. (``test_cli_review.py``
    pins the new wording.)"""
    lines = []
    for line in text.splitlines():
        stripped = line.lstrip()
        for old, new in _STAGE_RENAMES.items():
            if stripped.startswith(old):
                line = "  " + new + stripped[len(old) :]
                break
        if line.startswith(("  Check failed:", "  Verification failed:")):
            line = line.partition(":")[0] + ": ..."
        elif line.startswith(("  Not deep-checked", "  Not verified")):
            line = "  Not verified ..."
        lines.append(line)
    return "\n".join(lines)


def _failure_words_render_gap(path: str, old: Any, new: Any, cancelled: bool) -> bool:
    """Whether a `render` text differs only by those lines (and, on a cancelled
    review, by the cancelled lines the CLI words anew)."""
    if path not in ("render", "render_issues") or not isinstance(old, str) or not isinstance(new, str):
        return False
    old, new = _in_plain_words(_checks_unit_rename(old)), _in_plain_words(new)
    return old.splitlines() == new.splitlines() or (cancelled and _cancelled_render_gap(path, old, new))


def _allowed(name: str, path: str, legacy: dict[str, Any], canonical: dict[str, Any]) -> str | None:
    """Why ``path`` may differ for ``name``, or ``None`` when it may not."""
    lb, cb = legacy["body"], canonical["body"]
    head, _, rest = path.partition(".")
    if head == "error":
        legacy_sentence = isinstance(lb.get("detail"), str)
        if rest in _MESSAGE_PATHS and legacy_sentence and lb.get("detail") != cb.get("detail"):
            return "the server words its `detail` sentence differently"
        if rest in _MESSAGE_PATHS and "detail" not in lb and isinstance(cb.get("detail"), str):
            return "the newer shape sends a `detail` sentence where the original sent none"
        if rest in ("hint", "fix", "friendly_text", "payload_json.error.fix") and lb.get("hint") != cb.get("hint"):
            return "the server words the hint differently"
    if head == "wait" or path in ("dump.error", "render"):
        sentence = lb.get("error")
        if (
            name.startswith("verify__")
            and isinstance(sentence, str)
            and sentence.startswith("Pipeline stopped: ")
            and "failure" in cb
        ):
            if path in ("dump.error", "render") or rest in _MESSAGE_PATHS:
                return (
                    "a failure read back from storage said 'Pipeline stopped: <code>.'; "
                    "the sentence is rebuilt in a running check's form"
                )
    if cb.get("status") == "cancelled":
        why = _cancelled_gap(name, path)
        if why is not None:
            return why
    if path in ("dump.hint", "wait.hint") and lb.get("hint", "") != _failure(cb).get("hint", ""):
        return "the newer shape carries a hint the original did not"
    option_claim = path.startswith("wait.payload.claims[") and path.endswith("].claim")
    if option_claim and name.startswith("verify__status_needs_input"):
        return "LenzNeedsInputError.payload is the status dump: an option also carries its newer name `claim`"
    if path == "dump.chain_id" and "chain_id" in lb and "chain_id" not in cb:
        return "`chain_id` is not in the newer shape"
    if path == "event.task_id" and "task_id" in lb and "task_id" not in cb:
        return "review/citecheck webhooks drop `task_id` (never pollable); it reads the review or check id"
    if path == "event.result.completed_at" and name.startswith("webhook__verification_completed"):
        return "`result` also carries the newer `completed_at` beside `modified_at`"
    if path == "dump.costs.ask" and "ask" in lb.get("costs", {}) and "ask" not in cb.get("costs", {}):
        return "`ask` is no longer in `costs` in the current shape"
    if path.startswith("dump.ask.") and "ask" in lb and "ask" not in cb:
        return "`ask` is retired and no longer synthesized when the server omits it"
    if path in ("event.result.domain", "event.result.entities") or (
        path.startswith("event.needs_input.claims[") and path.endswith("].domain")
    ):
        return "`domain` and `entities` are retired from the newer shape"
    return KNOWN_GAPS.get((name, path))


#: Single gaps no rule covers, each with its reason.
KNOWN_GAPS: dict[tuple[str, str], str] = {
    ("review__delete_not_a_route.json", "error.code"): (
        "a route no SDK method calls: the original answered it without a JSON body"
    ),
    ("review__get_failed_every_assessment_failed.json", "dump.failure.hint"): "the server words the hint differently",
    ("review__get_failed_every_assessment_failed.json", "render"): "the same hint, printed by the CLI",
    ("review__get_failed_every_assessment_failed.json", "render_issues"): "the same hint, printed by the CLI",
    ("assess__single_one_claim.json", "render"): "the CLI no longer prints the deprecated `dissent`",
    ("extract__not_a_claim_beside_claims.json", "dump.status"): (
        "the newer shape answers `ready` when claims came back beside a non-claim"
    ),
    ("webhook__review_completed.json", "event.review.claims[0].verification.task_id"): (
        "the two recordings number their task ids differently (the newer payload has no delivery task_id)"
    ),
}


#: The fix line 3.0 gives a 404 (CHANGELOG "Changed"): 2.x said to retry.
_NOT_FOUND_FIX = (
    "Check the id or key the call names: nothing with it is visible to this credential. Retrying will not help."
)


def _intended(path: str, old: Any, new: Any, legacy: dict[str, Any]) -> str | None:
    """Why ``path`` changed on purpose in 3.0 (each listed in the CHANGELOG),
    or ``None``."""
    head, _, rest = path.partition(".")
    if head in ("error", "wait") and rest == "retryable" and old is MISSING and new in (True, False, None):
        return "3.0 sets `retryable` on every error"
    if legacy["status"] == 404 and head == "error":
        if rest == "type" and (old, new) == ("LenzError", "LenzNotFoundError"):
            return "3.0 raises LenzNotFoundError (a LenzError) for a 404"
        if rest in ("fix", "payload_json.error.fix") and new == _NOT_FOUND_FIX:
            return "3.0 says what to check on a 404 instead of advising a retry"
        if rest == "friendly_text" and isinstance(new, str) and new.endswith(_NOT_FOUND_FIX):
            return "the same fix line, printed by the CLI"
    return None


def _expected(name: str) -> dict[str, Any]:
    return json.loads((EXPECTED / name).read_text())


def _diff(a: Any, b: Any, path: str = "") -> list[tuple[str, Any, Any]]:
    if isinstance(a, dict) and isinstance(b, dict):
        out: list[tuple[str, Any, Any]] = []
        for key in sorted(set(a) | set(b)):
            out += _diff(a.get(key, MISSING), b.get(key, MISSING), f"{path}.{key}" if path else key)
        return out
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        out = []
        for i, (x, y) in enumerate(zip(a, b, strict=True)):
            out += _diff(x, y, f"{path}[{i}]")
        return out
    return [] if a == b else [(path, a, b)]


#: Attributes this release added to the webhook events. Everything else on an
#: event must read exactly as before.
NEW_EVENT_ATTRS = {"event_id", "failure", "reason", "claims"}

#: Fields added since the frozen release to models nested inside an event
#: (additive, defaulting empty): dropped wherever the frozen output has no such
#: key, at any depth. ``test_review_rows_carry_searched_pages`` pins them.
NEW_NESTED_FIELDS = {
    "searched_pages",
    "trace",
    "findings",
    "max_checks",
    "unchecked",
    "progress",
    "stats",
    "warnings",
    "result",
    "continuation",
    "pending_verifiers",
}


def _drop_new_nested(observed: Any, expected: Any) -> Any:
    if isinstance(observed, dict) and isinstance(expected, dict):
        return {
            k: _drop_new_nested(v, expected.get(k))
            for k, v in observed.items()
            if not (k in NEW_NESTED_FIELDS and k not in expected)
        }
    if isinstance(observed, list) and isinstance(expected, list) and len(observed) == len(expected):
        return [_drop_new_nested(o, e) for o, e in zip(observed, expected, strict=True)]
    return observed


def _old_event_attrs(observed: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
    if "event" not in observed:
        return observed
    event = observed["event"]
    added = set(event) - set(expected["event"])
    assert added <= NEW_EVENT_ATTRS, added
    kept = {k: v for k, v in event.items() if k in expected["event"]}
    return {**observed, "event": _drop_new_nested(kept, expected["event"])}


@pytest.mark.parametrize("name", [n for n in names() if n.startswith("webhook__")])
def test_original_shape_webhook_is_unchanged(name: str) -> None:
    expected = _expected(name)
    assert _old_event_attrs(observe(name, load("legacy", name)), expected) == expected


def _canonical_view(name: str, expected: dict[str, Any]) -> dict[str, Any]:
    fixture = load("canonical", name)
    got = _old_event_attrs(observe(name, fixture), expected)
    view = {k: v for k, v in got.items() if k not in ("dump", "dump_unset", "repr", "render_json")}
    if "event" in expected:
        # A review or citation check on an event: read it by attribute too.
        event = parse_webhook(fixture["body"])
        for key, old in expected["event"].items():
            value = getattr(event, key, None)
            if isinstance(old, dict) and hasattr(value, "model_dump"):
                view["event"][key] = attr_view(value, old)
    if "dump" in expected:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            cls = _model_for(name)
            model = (
                _extract_via_client(name, fixture["body"])
                if cls is models.ExtractedClaims
                else cls.model_validate(fixture["body"])
            )
            view["dump"] = attr_view(model, expected["dump"])
            returned = expected.get("wait", {}).get("returned")
            if returned is not None:
                # ``wait`` returns the polled result: read it by attribute too.
                view["wait"] = {"returned": attr_view(model.result, returned)}
    return view


def _canonical_names() -> list[str]:
    return [n for n in names() if (FIXTURES / "canonical" / n).exists()]


def _canonical_review_render_gap(name: str, path: str, canonical: dict[str, Any]) -> bool:
    """`lenz review` now renders canonical `findings`/`stats`/`unchecked` rather than
    deprecated `claims`/`summary`/`issues`/`citations` (which are the only fields in the
    pre-findings parity recordings)."""
    if not name.startswith("review__") or path not in ("render", "render_issues"):
        return False
    body = canonical.get("body") or {}
    return "findings" not in body and "stats" not in body


@pytest.mark.parametrize("name", _canonical_names())
def test_newer_shape_reads_the_same(name: str) -> None:
    expected = {k: v for k, v in _expected(name).items() if k not in ("render_json", "dump_unset", "repr")}
    got = _canonical_view(name, expected)
    legacy, canonical = load("legacy", name), load("canonical", name)
    gaps = [
        (path, old, new)
        for path, old, new in _diff(expected, got)
        if _allowed(name, path, legacy, canonical) is None
        and _intended(path, old, new, legacy) is None
        and not (canonical["body"].get("status") == "cancelled" and _cancelled_render_gap(path, old, new))
        and not _empty_debate_render_gap(path, old, new)
        and not _failure_words_render_gap(path, old, new, canonical["body"].get("status") == "cancelled")
        and not _ask_hint_render_gap(path, old, new)
        and not _usage_costs_render_gap(name, path, old, new)
        and not _domain_entities_render_gap(path, old, new)
        and not _canonical_review_render_gap(name, path, canonical)
    ]
    assert not gaps, "\n".join(f"{path}: {old!r} -> {new!r}" for path, old, new in gaps)


def test_every_known_gap_is_still_a_gap() -> None:
    """A listed gap that closed is stale: drop it, so the list stays exact."""
    stale = []
    for (name, path), _reason in KNOWN_GAPS.items():
        expected = {k: v for k, v in _expected(name).items() if k not in ("render_json", "dump_unset", "repr")}
        if path not in {p for p, _, _ in _diff(expected, _canonical_view(name, expected))}:
            stale.append((name, path))
    assert not stale


# ── Request bodies ──────────────────────────────────────────────────────────


def test_request_bodies_match_the_previous_release() -> None:
    """/review and /citecheck keep every body byte for byte, ``webhook_url``
    included in all three states (on those endpoints ``""`` means no webhook,
    so it must still be sent). A /verify or /verify/batch call with a webhook
    URL is unchanged too, except that since 3.2 /verify leaves out an empty
    ``source_url`` (it sent ``"source_url": ""``)."""
    from parity_requests import bodies

    assert bodies() == json.loads((FIXTURES / "requests.json").read_text())


# ── Schemas and pickles ─────────────────────────────────────────────────────


def test_model_schemas_match_the_previous_release() -> None:
    """Every model the previous release had publishes the same validation and
    serialization JSON schema: the newer names are properties, not fields."""
    from parity_static import schemas

    # Fields added since the frozen release. They are additive and optional
    # (a response without them parses as before), so they are left out of the
    # comparison; ``test_snippet_language_on_sources`` and
    # ``test_assess_rows_carry_searched_pages`` pin them.
    added_since_frozen = {
        "snippet_language",
        "searched_pages",
        "origin",
        "kept",
        "trace",
        "findings",
        "max_checks",
        "unchecked",
        "stats",
        "math",
        "visual",
        "item_id",
        "continuation",
        "pending_verifiers",
    }
    # ``language`` is a field of other models too, so it is dropped from
    # ``ExtractedClaims`` alone; ``test_extract_result_exposes_language`` pins it.
    added_to_models = {
        "ClaimLocation": {"index"},
        "ExtractedClaim": {"index"},
        "ExtractedClaims": {"language"},
        "ReviewEnvelope": {"progress", "warnings", "result"},
        "ReviewFull": {"progress", "warnings", "result"},
        "ReviewIssues": {"progress", "warnings", "result"},
        "ReviewListItem": {"result"},
        "Citecheck": {"result"},
        "Verification": {"url"},
        "VerificationListItem": {"url"},
    }

    # Models added since the frozen release, which the new fields reference:
    # they appear in a schema's ``$defs`` only through those fields.
    models_since_frozen = {
        "SearchedPage",
        "TraceSource",
        "VerificationTrace",
        "ReviewRegistered",
        "ReviewMetadataDifference",
        "SuggestedEditItem",
        "Suggestion",
        "FactFindingDetail",
        "CitationCited",
        "CitationSourcePage",
        "CitationRegistry",
        "CitationFindingDetail",
        "MathFindingDetail",
        "VisualFindingDetail",
        "Finding",
        "ExtractedStatement",
        "Check",
        "UncheckedItem",
        "RunProgress",
        "Stats",
        "TriageCounts",
        "RunWarning",
        "ReviewContinuation",
        "ReviewContinuationProgress",
        "ReviewContinueAccepted",
    }
    retired_since_frozen = {"similar_claims", "domain", "entities", "key_entities"}
    retired_from_models: dict[str, set[str]] = {}
    retired_models = {
        "RelatedVerifications",
        "SimilarVerification",
        "AskHistory",
        "AskMessage",
        "AskReply",
        "EntityRef",
        "ExtractedEntity",
        "ReviewEntity",
    }

    def _shape(schema: Any) -> Any:
        # Doc text (class docstrings) and deprecation markers may change; the
        # shape may not.
        if isinstance(schema, dict):
            return {
                k: _shape(
                    {n: p for n, p in v.items() if n not in added_since_frozen and n not in retired_since_frozen}
                    if k == "properties"
                    else {n: d for n, d in v.items() if n not in models_since_frozen and n not in retired_models}
                    if k == "$defs"
                    else v
                )
                for k, v in schema.items()
                if k not in ("description", "deprecated")
                and not (k == "$defs" and not set(v) - models_since_frozen - retired_models)
            }
        if isinstance(schema, list):
            return [_shape(v) for v in schema]
        return schema

    raw_frozen = json.loads((FIXTURES / "schemas.json").read_text())
    frozen = _shape({k: v for k, v in raw_frozen.items() if k.split(":")[0] not in retired_models})
    current = _shape(schemas())
    for key, schema in frozen.items():
        for gone in retired_from_models.get(key.split(":")[0], ()):
            schema.get("properties", {}).pop(gone, None)
        for model_name, fields in retired_from_models.items():
            if "$defs" in schema and model_name in schema["$defs"]:
                for gone in fields:
                    schema["$defs"][model_name].get("properties", {}).pop(gone, None)
    for key, schema in current.items():
        for gone in added_to_models.get(key.split(":")[0], ()):
            schema["properties"].pop(gone, None)
        for model_name in ("ClaimLocation", "ExtractedClaim", "Verification", "VerificationListItem"):
            if "$defs" in schema and model_name in schema["$defs"]:
                for gone in added_to_models[model_name]:
                    schema["$defs"][model_name].get("properties", {}).pop(gone, None)
    # Models the frozen release already had that a since-added model now
    # references (``FactFindingDetail.coverage`` -> ``Coverage``): they enter a
    # schema's ``$defs`` only through that added model, so a schema that did
    # not carry them before is compared without them.
    newly_reachable = {"Coverage"}
    for key, schema in current.items():
        frozen_defs = frozen.get(key, {}).get("$defs", {})
        defs = schema.get("$defs")
        if defs:
            for name in newly_reachable - set(frozen_defs):
                defs.pop(name, None)
            if not defs:
                schema.pop("$defs")
    assert {k: current.get(k) for k in frozen} == frozen


def test_objects_pickled_by_the_previous_release_still_dump() -> None:
    import base64
    import io
    import pickle

    class _Unpickler(pickle.Unpickler):
        def find_class(self, module: str, name: str) -> Any:
            if module == "lenz_io.models" and name in ("EntityRef", "ExtractedEntity", "ReviewEntity"):
                return type(name, (), {})
            return super().find_class(module, name)

    retired = {"domain", "entities", "key_entities", "similar_claims"}

    def _drop_retired(val: Any) -> Any:
        if isinstance(val, dict):
            return {k: _drop_retired(v) for k, v in val.items() if k not in retired}
        if isinstance(val, list):
            return [_drop_retired(v) for v in val]
        return val

    frozen = json.loads((FIXTURES / "pickles.json").read_text())
    assert frozen
    for name, blob in frozen.items():
        model = _Unpickler(io.BytesIO(base64.b64decode(blob))).load()
        assert _drop_retired(model.model_dump(mode="json")) == _drop_retired(_expected(name)["dump"]), name
