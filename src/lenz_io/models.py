"""Pydantic models mirroring the public Lenz API response surface.

Kept hand-written and small so customers can audit them. The shapes
mirror ``lenz/api/schemas/public_api.py`` server-side; contract tests
in ``tests/test_contract.py`` pin the cross-language invariant against
frozen JSON fixtures.

These models are the public, semver-stable surface. Renames here are
breaking changes that require a SDK major bump.

Vocabulary (applies across every claim-shaped response):

- ``claim``       : str           — the framed claim text
- ``verdict``     : str           — "True" | "Mostly True" | "Mixed" | "Mostly False" | "False" | "No Public Record"
- ``confidence``  : str           — "high" | "medium" | "low" (categorical)
- ``lenz_score``  : int | None    - 1-10 integer (deep / list; /assess omits)
"""

from __future__ import annotations

import copy
import os
import typing
from collections.abc import Callable, ItemsView, KeysView, ValuesView
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, BinaryIO, Literal, TypeAlias, TypedDict, TypeVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    field_validator,
    model_validator,
)
from typing_extensions import Required, Self, deprecated

from .errors import LenzInvalidResponseError, ResponseHeaders, unreadable_fields_error


def _json_copy(value: Any) -> Any:
    """A deep copy of parsed JSON (dicts, lists and scalars), several times
    faster than ``copy.deepcopy``; anything else is deep-copied."""
    if isinstance(value, dict):
        return {k: _json_copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_copy(v) for v in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return copy.deepcopy(value)


class _Body(dict[str, Any]):
    """A response body as the client parsed it (a JSON object), with the
    answer it came in: ``http_status``, ``headers`` and ``unreadable``, which
    turns a pydantic ``ValidationError`` met reading it into the error to
    raise. Only the outermost ``model_validate`` of a read sees one, so only
    the result a call returns carries the answer's status and headers.
    Pickled and copied as a plain ``dict``."""

    __slots__ = ("headers", "http_status", "unreadable")

    def __init__(
        self,
        parsed: dict[str, Any],
        *,
        http_status: int,
        headers: ResponseHeaders,
        unreadable: Callable[[ValidationError], Exception] | None = None,
    ) -> None:
        super().__init__(parsed)
        self.http_status = http_status
        self.headers = headers
        self.unreadable = unreadable

    def __reduce__(self) -> tuple[Any, ...]:
        return (dict, (dict(self),))


def _is_idempotent_replayed(headers: ResponseHeaders) -> bool:
    """True when the response carries ``Idempotent-Replayed: true`` (case-insensitive)."""
    value = headers.get("Idempotent-Replayed")
    return isinstance(value, str) and value.strip().lower() == "true"


class _Meta:
    """The answer a read came from: its HTTP status and headers. ``top`` says
    whether the model holding it is the result a call returned (its
    ``http_status`` / ``headers`` read these) or a model nested in one, which
    keeps them only to build an error about its own part of the body."""

    __slots__ = ("_nested", "headers", "http_status", "replayed", "top")

    def __init__(
        self,
        http_status: int,
        headers: ResponseHeaders,
        top: bool = True,
        replayed: bool | None = None,
    ) -> None:
        self.http_status = http_status
        self.headers = headers
        self.top = top
        self.replayed = _is_idempotent_replayed(headers) if (replayed is None and top) else bool(replayed)
        self._nested: _Meta | None = None

    def nested(self) -> _Meta:
        """The same answer, for a model nested in this one (made once)."""
        if not self.top:
            return self
        if self._nested is None:
            self._nested = _Meta(self.http_status, self.headers, top=False, replayed=False)
        return self._nested

    def __reduce__(self) -> tuple[Any, ...]:
        default = _is_idempotent_replayed(self.headers) if self.top else False
        if self.replayed == default:
            return (_Meta, (self.http_status, self.headers, self.top))
        return (_Meta, (self.http_status, self.headers, self.top, self.replayed))


class _Received:
    """What ``_raw`` holds for a model read from an answer: its part of the
    body (``body``) and the answer (``meta``). One private attribute for
    both, so a read costs no more pydantic bookkeeping per model than it did
    before ``http_status`` existed."""

    __slots__ = ("body", "meta")

    def __init__(self, body: dict[str, Any] | None, meta: _Meta) -> None:
        self.body = body
        self.meta = meta

    def __reduce__(self) -> tuple[Any, ...]:
        return (_Received, (self.body, self.meta))

    def __eq__(self, other: object) -> bool:
        # Pydantic compares private attributes: two results are equal when
        # their bodies are, whatever answer (status, headers) they came in,
        # as when ``_raw`` held the body alone.
        if isinstance(other, _Received):
            return self.body == other.body
        return self.body == other

    __hash__ = None  # type: ignore[assignment]


def _set_raw(model: Any, body: dict[str, Any] | None, meta: _Meta | None) -> None:
    """Store ``model``'s body as received, and the answer it came in. Written
    straight into pydantic's private store: ``__setattr__`` would cost more
    than the read of a small model."""
    value = body if meta is None else _Received(body, meta)
    private = getattr(model, "__pydantic_private__", None)
    if isinstance(private, dict):
        private["_raw"] = value
    else:
        model._raw = value


def _body_of(model: Any) -> Any:
    """``model``'s part of the body as received (``None`` if none)."""
    stored = getattr(model, "_raw", None)
    return stored.body if isinstance(stored, _Received) else stored


def _meta_of(model: Any) -> _Meta | None:
    """The answer ``model`` was read from (``None`` if none)."""
    stored = getattr(model, "_raw", None)
    return stored.meta if isinstance(stored, _Received) else None


def _mark_replayed(model: Any) -> None:
    """Mark ``model`` as originating from an idempotent replay (e.g., when a
    ``*_and_wait`` helper's initial POST carried ``Idempotent-Replayed: true``
    and the final result came from subsequent GET polls)."""
    if not isinstance(model, _Lax):
        return
    meta = _meta_of(model)
    if meta is not None:
        new_meta = _Meta(meta.http_status, meta.headers, top=meta.top, replayed=True)
    else:
        new_meta = _Meta(0, ResponseHeaders(), top=False, replayed=True)
    _set_raw(model, _body_of(model), new_meta)


def _unreadable_in(model: Any, exc: ValidationError, prefix: tuple[int | str, ...] = ()) -> LenzInvalidResponseError:
    """``LenzInvalidResponseError`` for a part of ``model``'s body (under
    ``prefix``) this release cannot read, met after the read (a property
    that reads a block on access): the answer's status and headers when the
    model was read from one (else 0 and none), and ``model``'s ``raw``."""
    meta = _meta_of(model)
    status = meta.http_status if meta is not None else 0
    return unreadable_fields_error(
        exc,
        body=model.raw if isinstance(model, _Lax) else None,
        status_code=status,
        headers=meta.headers if meta is not None else None,
        what=f"The API answered HTTP {status}" if status else "",
        prefix=prefix,
    )


def _no_result(status: Any) -> LenzInvalidResponseError:
    """``LenzInvalidResponseError`` for a ``completed`` status poll that
    carries no ``result`` (absent or ``null``): the run ended, but its
    verification cannot be read."""
    body = _body_of(status)
    sent = isinstance(body, dict) and body.get("result") is not None
    line: Any = (
        {"type": "model_type", "loc": ("result",), "input": body.get("result"), "ctx": {"class_name": "Verification"}}
        if sent and isinstance(body, dict)
        else {"type": "missing", "loc": ("result",), "input": body}
    )
    exc = ValidationError.from_exception_data(type(status).__name__, [line])
    err = _unreadable_in(status, exc)
    err.message = (
        f"The API answered HTTP {err.status_code} with status completed and no result: "
        "the run ended, but its verification cannot be read."
        if err.status_code
        else "A status completed with no result: the run ended, but its verification cannot be read."
    )
    err.cause = "A completed status carries the verification in result; this answer has none."
    err.args = (err.message,)
    err.__cause__ = exc
    return err


def _read_block(
    parent: Any, cls: type[_M], data: Any, prefix: tuple[int | str, ...], context: dict[str, Any] | None = None
) -> _M:
    """``cls`` read from ``data``, a block of ``parent``'s body under
    ``prefix``: a field this release cannot read raises
    ``LenzInvalidResponseError`` (the pydantic error as its cause)."""
    try:
        return cls.model_validate(data, context=context)
    except ValidationError as exc:
        raise _unreadable_in(parent, exc, prefix) from exc


def _null_reads_unsent(
    cls: type[BaseModel], value: Any, handler: ValidatorFunctionWrapHandler, info: ValidationInfo
) -> Any:
    """A wrap validator for an optional field typed without ``None`` (its 3.x
    annotation, kept) that the API can send as ``null`` (a stored replay, a
    value it has none of): read as the field was not sent (its 3.x default),
    or as ``None`` with ``legacy_aliases=False``; never a
    ``ValidationError``. Registered on those fields only."""
    if value is not None:
        return handler(value)
    try:
        return handler(value)
    except ValidationError:
        if not _legacy(info):
            return None
        name = info.field_name
        field = cls.model_fields.get(name) if name else None
        if field is None or field.is_required():
            raise
        return field.get_default(call_default_factory=True)


#: Per model class: the (attribute, JSON key) of each field that can hold a
#: model (alone or in a list), the only ones ``_hand_out_raw`` visits.
_NESTED_FIELDS: dict[type, tuple[tuple[str, str], ...]] = {}


def _holds_a_model(annotation: Any) -> bool:
    # ``list[X]`` is an instance of ``type`` on Python 3.10: check the
    # origin first.
    if typing.get_origin(annotation) is None and isinstance(annotation, type):
        return issubclass(annotation, BaseModel)
    return any(_holds_a_model(arg) for arg in typing.get_args(annotation))


def _nested_fields(cls: type) -> tuple[tuple[str, str], ...]:
    fields = _NESTED_FIELDS.get(cls)
    if fields is None:
        fields = tuple(
            (name, field.alias or name)
            for name, field in cls.model_fields.items()  # type: ignore[attr-defined]
            if _holds_a_model(field.annotation)
        )
        _NESTED_FIELDS[cls] = fields
    return fields


def _hand_out_raw(model: Any, original: Any, meta: _Meta | None = None) -> None:
    """``model``'s ``raw`` is ``original`` (its part of the body as received),
    and each model nested in it gets the part under its own key (or index).
    A nested model the body did not carry (filled in by the SDK) gets
    ``None``; a model passed in already read keeps its own. In a list whose
    length the reading changed, each item still gets the part at its index
    when that part is an object. ``meta``: the answer the body came in, kept
    by every model of the read (see ``_Meta``)."""
    if not isinstance(original, dict):
        _set_raw(model, None, meta)
        return
    _set_raw(model, dict(original) if isinstance(original, _Body) else original, meta)
    values = model.__dict__
    inner = meta.nested() if meta is not None else None
    for name, key in _nested_fields(type(model)):
        value = values.get(name)
        part = original.get(key)
        if isinstance(value, _Lax):
            _hand_out_one(value, part, inner)
        elif isinstance(value, list):
            parts = part if isinstance(part, list) else ()
            for index, item in enumerate(value):
                if isinstance(item, _Lax):
                    _hand_out_one(item, parts[index] if index < len(parts) else None, inner)


def _part_of(parent: Any, key: str, index: int | None = None) -> Any:
    """The part of ``parent``'s body as received under ``key`` (and at
    ``index`` in it), or ``None``."""
    raw = _body_of(parent)
    part = raw.get(key) if isinstance(raw, dict) else None
    if index is not None:
        part = part[index] if isinstance(part, list) and 0 <= index < len(part) else None
    return part


def _as_received(built: _M, parent: Any, key: str, index: int | None = None) -> _M:
    """``built``, a model a property of ``parent`` read from what the server
    sent under ``key``, with its ``raw`` (and its nested models') set from
    ``parent``'s body as received: ``None`` for a block the SDK made up."""
    meta = _meta_of(parent)
    _hand_out_raw(built, _part_of(parent, key, index), meta.nested() if meta is not None else None)
    return built


def _hand_out_one(value: _Lax, part: Any, meta: _Meta | None) -> None:
    if isinstance(part, _Lax):
        return  # an existing result, nested as it is: it keeps its own
    _hand_out_raw(value, part, meta)


class _Lax(BaseModel):
    """Base model that tolerates extra fields.

    The Lenz API may add fields in minor versions; we don't want to break
    customers' deserialisation when that happens. Strict validation runs
    in ``tests/test_contract.py`` via a per-test ``extra="forbid"``
    override so rename misses don't slip through silently.
    """

    model_config = ConfigDict(extra="allow")

    #: Whether this result was read with the 2.x aliases filled in (the
    #: client's ``legacy_aliases``); nested reads made by its properties
    #: follow it.
    _legacy_aliases: bool = PrivateAttr(default=True)

    #: The JSON object this model was read from, as received (see ``raw``),
    #: or a ``_Received`` holding it with the answer it came in (see
    #: ``http_status`` / ``headers``).
    _raw: Any = PrivateAttr(default=None)

    @classmethod
    def model_validate(cls, obj: Any, **kwargs: Any) -> Self:
        """Pydantic's ``model_validate`` (every keyword passed through), which
        also gives the result (and every model nested in it) its ``raw``: the
        object read, kept as it is (a read never changes its input), each
        nested model its own part of it. Done here, once per read, rather
        than in a validator that would run for every nested model, and on
        the outermost read, which sees the object before any validator fills
        in a 2.x alias."""
        try:
            model = super().model_validate(obj, **kwargs)
        except ValidationError as exc:
            # A field of an answer this release cannot read (``{"claims": "x"}``):
            # the client's error for an unreadable answer, with the response.
            if isinstance(obj, _Body) and obj.unreadable is not None:
                raise obj.unreadable(exc) from exc
            raise
        if isinstance(obj, dict) and isinstance(model, _Lax):
            _hand_out_raw(model, obj, _Meta(obj.http_status, obj.headers) if isinstance(obj, _Body) else None)
        return model

    @property
    def http_status(self) -> int | None:
        """The HTTP status of the answer this result was read from (``200``,
        or ``202`` for a receipt such as ``TaskAccepted`` or
        ``ReviewStarted``; ``409`` for a ``ReviewStarted`` / ``CitecheckStarted``
        a 409 naming the job settled). ``None`` on a model nested in a result
        (``TaskStatus.result``, an ``AssessResponse.claims`` row, ...), on a
        result the SDK builds (``BatchItemResult``), on the items an ``iter()``
        yields (each is nested in a page), on a webhook's models and on a
        model you validate yourself. Not part of ``model_dump()``. Since 3.2."""
        meta = _meta_of(self)
        return meta.http_status if meta is not None and meta.top else None

    @property
    def headers(self) -> ResponseHeaders | None:
        """The headers of the answer this result was read from, as a
        read-only mapping whose lookups ignore case (the type errors carry as
        ``exc.headers``): ``result.headers["x-request-id"]``, or a receipt's
        ``Location`` and ``Retry-After``. ``None`` wherever ``http_status``
        is. Not part of ``model_dump()``. Since 3.2."""
        meta = _meta_of(self)
        return meta.headers if meta is not None and meta.top else None

    @property
    def idempotent_replayed(self) -> bool:
        """True when the final POST response carried ``Idempotent-Replayed: true``
        (case-insensitive), indicating the server returned a stored idempotent
        replay without starting new work.

        This includes SDK retries after a dropped connection or timeout where
        the retry receives the stored replay of the first attempt's response.
        Defaults to ``False`` when the header is absent or not ``true`` (for
        example on a fresh request, or on a 409-settled receipt where
        ``settled_by_conflict`` is ``True``), on unrelated nested models, and on
        models constructed directly. Preserved across polls by ``*_and_wait``
        helpers and ``wait(accepted)`` (including items from a replayed
        ``BatchAccepted``). Not part of ``model_dump()``."""
        meta = _meta_of(self)
        return meta.replayed if meta is not None else False

    @property
    def raw(self) -> dict[str, Any] | None:
        """The JSON object this result was read from, exactly as received: a
        deep copy (plain dicts, lists, strings, numbers, booleans and
        ``None``), with no 2.x alias, default or renamed value in it, whatever
        the client's ``legacy_aliases``. Every access returns a new copy, so
        changing what it returned changes nothing. It is the object the model
        was read from, not a copy taken then: when you validate a dict of
        your own, changing that dict in place (or a mutable unknown field of
        the model, which shares it) changes what ``raw`` returns. A client's
        reads hand the model a freshly parsed body.

        Set on every result a client call returns and on every model nested
        in one, each holding its own part of the body (``TaskStatus.result``,
        each of ``AssessResponse.claims``, each of ``ReviewFull.claims``, ...).
        A parsed webhook's models hold the object the SDK built them from
        (the payload as received is ``event.raw``). A ``ReviewStarted`` /
        ``CitecheckStarted`` that a 409 naming the job settled holds that 409's
        body. ``None`` on a ``BatchItemResult`` (the SDK builds it; its
        ``verification`` and ``status_detail`` hold theirs) and on a value
        that is not a JSON object. ``None`` on a model built with keyword
        arguments (``Model(field=...)``): only ``model_validate`` (what the
        clients and ``parse_webhook`` use) reads a body. Since 3.2."""
        body = _body_of(self)
        return _json_copy(body) if isinstance(body, dict) else None

    @classmethod
    def _as_sent(cls, data: Any) -> Any:
        """The body as read with ``legacy_aliases=False``: as sent."""
        return data

    @model_validator(mode="after")
    def _remember_how_it_was_read(self, info: ValidationInfo) -> Any:
        # Only a read made with a context decides: pydantic runs this again
        # when an existing result is nested in a new model (built with no
        # context), which must not reset how that result was read.
        if info.context is not None:
            self._legacy_aliases = _legacy(info)
        return self


class Result(_Lax):
    """The base of every result a call returns: ``http_status`` and
    ``headers`` are always set on it (an ``int`` and a ``ResponseHeaders``,
    never ``None``), so code handling any call's result can read them
    without a check: ``def log(result: Result) -> None: ...``.

    Every method returning a top-level result is annotated with a subclass
    (``AssessResponse``, ``TaskStatus``, ``ReviewFull``, ...). ``verify``
    returns a ``TaskAcceptedResult`` and ``verifications.get`` a
    ``VerificationResult``: ``TaskAccepted`` and ``Verification`` are also
    nested in other results (``BatchAccepted.items``,
    ``TaskStatus.result``), where ``http_status`` stays ``None``. Models
    nested in a result (an ``AssessResponse.claims`` row, ...) and results
    the SDK builds (``BatchItemResult``, ``verify_and_wait``'s
    ``Verification``) are not ``Result`` instances.

    A ``Result`` not read from an answer (one you validate yourself, a
    webhook's) has ``http_status`` 0 and empty ``headers``. Since 3.2."""

    @property
    def http_status(self) -> int:
        """The HTTP status of the answer this result was read from (``200``,
        ``202`` for a receipt, ``409`` for a ``ReviewStarted`` /
        ``CitecheckStarted`` a 409 naming the job settled); 0 when it was not
        read from an answer. Not part of ``model_dump()``. Since 3.2."""
        meta = _meta_of(self)
        return meta.http_status if meta is not None and meta.top else 0

    @property
    def headers(self) -> ResponseHeaders:
        """The headers of the answer this result was read from, as a
        read-only mapping whose lookups ignore case
        (``result.headers["x-request-id"]``, a receipt's ``Location``); empty
        when it was not read from an answer. Not part of ``model_dump()``.
        Since 3.2."""
        meta = _meta_of(self)
        return meta.headers if meta is not None and meta.top else ResponseHeaders()


# ── Reading the current response shape ───────────────────────────────────
#
# Since 3.0 the SDK asks for the API's 2026-10-11 response shape and reads
# only that shape from its own calls (webhooks of both shapes are still
# parsed; see ``webhooks.py``). The current shape renames a handful of 2.x
# fields (``claim_text`` -> ``claim``, ``modified_at`` -> ``completed_at``, a
# failed item's ``error`` / ``error_code`` / ``failure_reason`` -> one
# ``failure`` block, ...).
#
# Every 2.x name stays as a DEPRECATED alias with its 2.x value, so 2.x code
# runs unchanged:
#
# * The 2.x fields are model fields, filled from the current ones in a
#   ``before`` validator (only where the body does not carry them).
# * The current names are read-only properties over what the server sent.
#   They are not model fields, so ``model_dump()`` shows the body as sent plus
#   the 2.x fields.
#
# A few models are also built from webhook payloads of the original shape
# (a review, a citation check, a failure block, a needs-input option); those
# keep reading it.

#: The validation-context key a client sets to ``False`` for
#: ``legacy_aliases=False``: no 2.x field is filled in, and no field the
#: current shape sends is rewritten to its 2.x value.
LEGACY_ALIASES = "legacy_aliases"


_M = TypeVar("_M", bound=BaseModel)


def _legacy(info: ValidationInfo | None) -> bool:
    """Whether this read fills in the 2.x aliases (the default: every read
    not made by a client given ``legacy_aliases=False``)."""
    context = info.context if info is not None else None
    return not (isinstance(context, dict) and context.get(LEGACY_ALIASES) is False)


def _null_as_sent(value: Any, handler: ValidatorFunctionWrapHandler, info: ValidationInfo) -> Any:
    """A wrap validator for a field that ``legacy_aliases=False`` may leave
    ``None`` although it is typed otherwise for 3.x code: a 2.x value the SDK
    would compute, or a current field the 2.x reading rewrote from ``null``."""
    if value is None and not _legacy(info):
        return None
    return handler(value)


def _unsent_as_none(model: _M, info: ValidationInfo, *names: str) -> _M:
    """With ``legacy_aliases=False``: each of ``names`` the server did not
    send reads ``None`` (not a default that looks like a value), and stays
    out of ``model_fields_set``, so ``model_dump(exclude_unset=True)`` is
    the body as sent."""
    if not _legacy(info):
        for name in names:
            if name not in model.model_fields_set:
                model.__dict__[name] = None
    return model


def _legacy_view(model: _M) -> _M:
    """``model`` as the default (2.x-aliased) reading would have it: itself
    when it was read that way, else read again from what the server sent.
    Errors are built from this, so they are the same whatever
    ``legacy_aliases`` a client has."""
    if getattr(model, "_legacy_aliases", True):
        return model
    try:
        return type(model).model_validate(model.model_dump(exclude_unset=True))
    except ValidationError as exc:
        raise _unreadable_in(model, exc) from exc


def _context(model: BaseModel) -> dict[str, Any] | None:
    """The validation context a nested read made by ``model`` passes on."""
    return None if getattr(model, "_legacy_aliases", True) else {LEGACY_ALIASES: False}


#: The one code for "the input holds nothing that can be checked", in the
#: newer response shape. The original shape spells it per endpoint:
#: ``not_a_claim`` (/extract, /verify) and ``no_claim`` (/assess, /review).
NO_CHECKABLE_CLAIM = "no_checkable_claim"
_OLD_NO_CLAIM_CODES = ("not_a_claim", "no_claim")


def _new_code(code: Any) -> Any:
    """An old per-endpoint spelling of "nothing checkable" -> the one new code."""
    return NO_CHECKABLE_CLAIM if code in _OLD_NO_CLAIM_CODES else code


def _old_code(code: Any, old: str) -> Any:
    """The new code -> the spelling ``old`` this field always carried."""
    return old if code in (NO_CHECKABLE_CLAIM, *_OLD_NO_CLAIM_CODES) else code


def _is_newer(data: Any, key: str) -> bool:
    """A dict carrying ``key`` (a key only the current response shape sends)."""
    return isinstance(data, dict) and key in data


def _utc_day(iso: Any) -> Any:
    """The UTC calendar day of an ISO-8601 string, or ``None``."""
    if not isinstance(iso, str) or not iso:
        return None
    try:
        when = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).date()


def _modified_at_from(created_at: Any, completed_at: Any) -> str | None:
    """The original ``modified_at`` rule: the completion time when it falls on a
    later UTC calendar day than the creation time, else ``None``."""
    created, completed = _utc_day(created_at), _utc_day(completed_at)
    if created is None or completed is None or completed <= created:
        return None
    return str(completed_at)


def _fill_modified_at(data: Any) -> Any:
    """A newer-shape verification (``completed_at``, no ``modified_at``):
    add the original ``modified_at``."""
    if _is_newer(data, "completed_at"):
        return _fill(data, modified_at=_modified_at_from(data.get("created_at"), data.get("completed_at")))
    return data


def _fill(data: dict[str, Any], **values: Any) -> dict[str, Any]:
    """``data`` with each of ``values`` added where the key is missing."""
    return {**{k: v for k, v in values.items() if k not in data}, **data}


def _sent(model: BaseModel, key: str) -> Any:
    """The value the server sent under ``key`` when it is not a field of this
    release's model (a newer-shape key), else ``None``."""
    extra = model.__pydantic_extra__ or {}
    return extra.get(key)


_T = TypeVar("_T")

#: The types a property reads a newer-shape key as (strict: ``1`` is not a
#: ``bool``, ``True`` not an ``int``).
_STR: TypeAdapter[str] = TypeAdapter(str)
_INT: TypeAdapter[int] = TypeAdapter(int)
_BOOL: TypeAdapter[bool] = TypeAdapter(bool)
_STRS: TypeAdapter[list[str]] = TypeAdapter(list[str])
_LIST: TypeAdapter[list[Any]] = TypeAdapter(list[Any])


def _sent_as(model: BaseModel, key: str, kind: TypeAdapter[_T]) -> _T | None:
    """``_sent(model, key)`` read as ``kind``: ``None`` when not sent (or
    ``null``); a value of another type raises ``LenzInvalidResponseError``
    (as a field of the wrong type does on the read itself), never read as
    not sent."""
    sent = _sent(model, key)
    if sent is None:
        return None
    try:
        return kind.validate_python(sent, strict=True)
    except ValidationError as exc:
        raise _unreadable_in(model, exc, (key,)) from exc


#: Closed set of failure causes on a ``failed`` verification, mirroring the
#: Node SDK's ``FailureClass`` union. Exported for callers who want exhaustive
#: matching:
#:
#:     from lenz_io import FailureClass
#:
#: The model fields themselves stay ``str`` — the SDK must not reject a class
#: the server adds after this release was cut. A check that found no public
#: record to weigh is not a failure: it completes with the verdict
#: ``"No Public Record"`` (see :data:`VerificationVerdict`), so
#: ``insufficient_evidence`` is no longer a class a failed check carries. A
#: server older than that change may still send it; the fields read it as a
#: plain string.
FailureClass = Literal[
    "upstream_unavailable",
    "invalid_input",
    "cancelled",
    "internal",
]


#: The five verdict labels a check can return. A documentation and comparison
#: alias, like ``FailureClass``: the ``verdict`` fields stay ``str``, so a label
#: the API adds later still reads.
VerdictLabel = Literal["True", "Mostly True", "Mixed", "Mostly False", "False"]

#: A verdict as read on an assess row or a review's assessment: one of the
#: five labels, ``"No Public Record"`` when the reviewers found no public record
#: that would show the claim (a completed check with a confidence band, never
#: ``"high"``, and no score), or ``"Error"`` on a failed row (deprecated there:
#: read ``status == "failed"``). The ``"Error"`` value is deprecated and will be
#: removed in a future major release (4.0). Fields stay ``str``::
#:
#:     from lenz_io import Verdict
#:     FALSE_ISH: set[Verdict] = {"False", "Mostly False"}
#:     if row.verdict in FALSE_ISH: ...
Verdict = Literal["True", "Mostly True", "Mixed", "Mostly False", "False", "No Public Record", "Error"]

#: A verdict as read on a ``/verify`` verification (``Verification``,
#: ``VerificationListItem``, a verification webhook's ``result``): the five
#: labels, or ``"No Public Record"`` when the check found nothing public to
#: weigh the claim against. A completed check, not a failure; it carries
#: ``lenz_score`` ``None`` and a ``confidence``. ``VerdictLabel`` stays the five
#: labels (what ``assess`` and a score band speak). The fields stay ``str``::
#:
#:     from lenz_io import VerificationVerdict
#:     if v.verdict == "No Public Record": ...
VerificationVerdict = Literal["True", "Mostly True", "Mixed", "Mostly False", "False", "No Public Record"]

#: A confidence band, as read on a verification or an assess row.
Confidence = Literal["low", "medium", "high"]

#: A legacy ``/verify`` depth: ``"standard"`` or ``"low"`` (fewer sources).
#: Both are priced the same, 1 check. ``/check`` takes no depth. The
#: ``depth=`` arguments stay ``str``.
Depth = Literal["standard", "low"]


class CheckItemInput(TypedDict, total=False):
    """One statement item for ``check()`` / ``check_and_wait()``.

    Pass ``statement`` (1 to 2,000 characters), optionally with ``context``,
    ``positions``, or citation target fields (``url``, ``doi``, ``cite``,
    ``quotes``, ``cited_title``, ``cited_authors``, ``cited_year``,
    ``cited_journal``, ``source_text``, ``published_date``).

    ``review_index`` (0-based index in a parent review when ``review_id`` is
    set) is **deprecated**: pass ``item_ids`` to ``continue_review()`` instead.
    """

    statement: str
    claim: str
    positions: list[dict[str, Any]]
    context: str
    review_index: int
    url: str
    doi: str
    cite: str
    quotes: list[str]
    cited_title: str
    cited_authors: list[str]
    cited_year: str
    cited_journal: str
    source_text: str
    published_date: str


class SuppliedSource(TypedDict, total=False):
    """A caller-supplied source document.

    When provided to ``verify``, ``verify_batch``, ``review``, or ``citecheck``,
    matching citations will draw support from the supplied full text.
    """

    text: Required[str]
    url: str
    doi: str
    cite: str
    title: str
    published_date: str


class Source(_Lax):
    """A single citation backing a verification."""

    source_name: str = ""
    title: str = ""
    url: str = ""
    # The passage around the quoted sentence(s) on the source page, in the
    # page's own language: up to ~2,000 characters, and it may contain line
    # breaks. ``…`` marks a cut paragraph, `` … `` separates two passages.
    snippet: str = ""
    # The language of ``snippet``, the source page's own language, as an ISO
    # 639-1 code (e.g. ``"uk"``) when it is not English; None for English or
    # unknown.
    snippet_language: str | None = None
    date: str = ""
    origin: str = "web"

    @field_validator("origin", mode="before")
    @classmethod
    def _coerce_origin(cls, value: Any) -> Any:
        if not value:
            return "web"
        return value


#: Alias for Source representing cited or supporting evidence.
Evidence = Source


class DebateSide(_Lax):
    """One side of the legacy ``debate_pro`` / ``debate_con`` audit blocks.

    The pipeline no longer runs that stage, so current verifications
    may leave both ``None``."""

    role: str = ""
    argument: str = ""
    rebuttal: str = ""


class Assessment(_Lax):
    """One reviewer's structured assessment.

    Current verifications carry three reviewers, ``Reviewer A`` to
    ``Reviewer C``, all running the same checks over the evidence, plus
    ``Reviewer D`` and ``Reviewer E`` when those three disagree. Their
    ``focus_area`` reads ``"Sources, evidence fit and wording"``, and
    ``warnings`` holds the source issues, evidence gaps and precision issues
    that reviewer found, in one list.

    Older verifications carry specialist panelists instead, one warning
    category each: logical fallacies (Logic Examiner), precision issues
    (Precision Analyst), weakest sources (Source Auditor) and, before
    2026-06, missing context (Context Analyst).

    ``panelist_name`` is a display value, not a stable key — don't branch
    on it. ``score`` is a reviewer-level 1-10 sub-score, distinct from the
    top-level ``lenz_score`` on a ``Verification``.
    """

    panelist_name: str = ""
    focus_area: str = ""
    score: float | None = None
    reasoning: str = ""
    warnings: list[str] = Field(default_factory=list)


class Audit(_Lax):
    """Nested explainability block — for callers who want the panel's work."""

    adjudication_summary: str = ""
    assessments: list[Assessment] = Field(default_factory=list)
    debate_pro: DebateSide | None = None
    debate_con: DebateSide | None = None
    panel_agreement: str = ""


class TraceSource(_Lax):
    """A web source cited by the verification panel in ``VerificationTrace``."""

    title: str = ""
    url: str = ""
    source_name: str = ""


class VerificationTrace(_Lax):
    """Compact summary of how a completed verification reached its verdict."""

    sources_researched: int = 0
    evidence_count: int = 0
    key_sources: list[TraceSource] = Field(default_factory=list)
    #: Each item is a :data:`VerificationVerdict` string (typed as ``str`` so a
    #: future verdict label never fails validation).
    panel_verdicts: list[str] = Field(default_factory=list)


class CandidateClaim(_Lax):
    """One of multiple distinct claims framing found in the submitted text."""

    _null_ok = field_validator("text", mode="wrap")(classmethod(_null_reads_unsent))

    #: **Deprecated**, use :attr:`claim` (the same string).
    text: str = Field(default="", json_schema_extra={"deprecated": True})

    @model_validator(mode="before")
    @classmethod
    def _read_newer_shape(cls, data: Any, info: ValidationInfo) -> Any:
        if not _legacy(info):
            return cls._as_sent(data)
        if _is_newer(data, "claim"):
            return _fill(data, text=data["claim"])
        return data

    @property
    def claim(self) -> str:
        """The option's claim. Replaces ``text``, which is deprecated and kept."""
        sent = _sent_as(self, "claim", _STR)
        return sent if sent is not None else self.text


#: Closed set of ``coverage.status`` values. Exported for exhaustive matching;
#: the model field stays ``str`` so the SDK never rejects a status the server
#: adds after this release was cut.
CoverageStatus = Literal["covered", "uncovered", "pending_timestamp"]

#: Closed set of ``coverage.reasons`` values — why a verdict is NOT covered.
#: Deliberately smaller than the internal gate's vocabulary: ``plan`` and
#: ``depth`` are actionable, ``account`` means the account turned warranty
#: certificates off (a verification that already carries a certificate keeps
#: it), ``verdict`` is a product rule you design around, ``quality`` covers
#: everything you can neither act on nor define, and ``withdrawn`` /
#: ``issue_failed`` are statements about Lenz rather than about your claim.
CoverageReason = Literal[
    "plan",
    "account",
    "depth",
    "verdict",
    "quality",
    "withdrawn",
    "issue_failed",
]


class Coverage(_Lax):
    """Whether this verdict carries Lenz's warranty, for YOUR account.

    Present only when covered verification is enabled on the account's plan;
    ``None`` otherwise. It describes the pair (your account, this analysis),
    not the analysis alone — each certificate is issued strictly to your
    account, so the block you see is never another customer's.

    ``reasons`` is empty exactly when ``status`` is not ``"uncovered"``.

    The money fields are three, not two: ``currency`` is ISO 4217 and the
    amounts are integers in **major units** — ``cap=10000`` means ten
    thousand, not a hundred. They are contract figures, not amounts a payment
    processor charges. Read ``currency``; do not assume EUR.
    """

    status: str = "uncovered"
    reasons: list[str] = Field(default_factory=list)
    certificate_id: str | None = None
    certificate_url: str | None = None
    #: The date the verdict is warranted AS OF — the analysis time, not the
    #: issue time. ``None`` when there is no certificate.
    as_of: str | None = None
    currency: str = ""
    cap: int = 0
    aggregate: int = 0
    terms_version: str = ""


class Certificate(Result):
    """The signed warranty certificate, byte-identical to the public document.

    Everything needed to verify the record **without Lenz**: ``leaf`` is the
    digest the ``signature`` is over, ``anchors`` carries the qualified
    (RFC 3161 / eIDAS) timestamp and the OpenTimestamps receipt, and
    ``verifier_url`` / ``keys_url`` point at the open-source checker and the
    published keys.

    A withdrawn certificate is still served — it is the record of what was
    warranted, and ``withdrawn_at`` is on it.
    """

    #: An INT on the wire, unlike ``record_version`` which is a string. Not a
    #: tidy asymmetry, but it is what the server sends: `record_version` is
    #: part of the signed leaf and has always been a string, while
    #: `document_version` versions the envelope around it.
    document_version: int = 0
    certificate_id: str = ""
    record_version: str = ""
    #: The signed payload: the exact statement, verdict, warnings, sources and
    #: caps. This is what the leaf is computed over — treat it as opaque and
    #: pass it to the verifier rather than reconstructing it.
    payload: dict[str, Any] = Field(default_factory=dict)
    leaf: str = ""
    signature: str | None = None
    key_id: str | None = None
    anchors: dict[str, Any] = Field(default_factory=dict)
    withdrawn_at: str | None = None
    keys_url: str = ""
    verifier_url: str = ""


def _none_to_str(value: Any) -> Any:
    return "" if value is None else value


def _none_to_int(value: Any) -> Any:
    return 0 if value is None else value


def _none_to_list(value: Any) -> Any:
    return [] if value is None else value


def _none_to_bool(value: Any) -> Any:
    return False if value is None else value


CertificateStatus: TypeAlias = Literal["covered", "pending_timestamp", "withdrawn"]


class CertificateSummary(_Lax):
    """Summary of one Covered Verification warranty certificate from ``GET /certificates``."""

    _null_str = field_validator(
        "certificate_id",
        "certificate_url",
        "status",
        "statement",
        "verdict",
        "as_of",
        "issued_at",
        "currency",
        "terms_version",
        mode="before",
    )(_none_to_str)
    _null_int = field_validator("cap", "aggregate", mode="before")(_none_to_int)

    certificate_id: str = ""
    certificate_url: str = ""
    status: str = ""
    statement: str = ""
    verdict: str = ""
    as_of: str = ""
    issued_at: str = ""
    timestamped_at: str | None = None
    withdrawn_at: str | None = None
    review_id: str | None = None
    check_id: str | None = None
    currency: str = ""
    cap: int = 0
    aggregate: int = 0
    terms_version: str = ""


class CertificateListPage(Result):
    """One page of warranty certificates from ``GET /certificates``."""

    items: list[CertificateSummary] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 20


class Verification(_Lax):
    """Full verification report — returned by ``verify_and_wait``,
    ``verifications.get``, the ``/verify/status/{task_id}`` polling
    endpoint, and the webhook payload.

    The verdict block is FLAT at top level (was nested ``Verdict`` object
    pre-unify). ``created_at`` + ``completed_at`` are the only timestamp
    fields on the API surface (``modified_at`` is the deprecated 2.x name of
    the second); a claim's ``published_at`` is not part of the API.

    API claims are private by default and referenced by ``verification_id``
    only; verdicts are cached strictly per account (24h default, 1h for
    time-sensitive claims), never shared across customers.

    ``visibility`` is ``'private' | 'unlisted' | 'public'``. It
    echoes what you set on submit ('private'/'unlisted' are settable;
    'public' can only be read, for listed claims). ``url`` returns as the
    address of the verification's page on lenz.io (``None`` when there is no
    page).
    """

    verification_id: str = ""
    claim: str = ""
    # 'private' | 'unlisted' | 'public'. Read-back of the claim's visibility.
    visibility: str = ""
    # 'standard' | 'low'. Read-back of the depth the verdict was actually
    # produced with — a 'low' request served from cache reads 'standard'.
    # "" on servers that predate the field (``_Lax`` tolerates its absence).
    depth: str = ""
    presumed_intent: str = ""
    # Verdict block (flat)
    #: One of :data:`VerificationVerdict` (the five labels, or
    #: ``"No Public Record"``); a ``str``, so a label added later still reads.
    verdict: str = ""
    confidence: str = "low"  # "high" | "medium" | "low"
    #: 1-10 integer; ``None`` on a ``"No Public Record"`` verification.
    lenz_score: int | None = None
    # The analysis's key finding: one declarative sentence stating the
    # most important fact it established (2.6.0). "" on legacy claims
    # that were never backfilled.
    key_finding: str = ""
    executive_summary: str = ""
    warnings: list[str] = Field(default_factory=list)
    #: A suggested rewrite of ``claim`` that this verification's findings
    #: support, to use in place of the original sentence. It has not been
    #: verified itself: before using it, review it or run it through
    #: ``client.verify(...)``. ``None`` for a True verdict, when the findings
    #: establish no correction, and on verifications that predate the field
    #: (or a server that does not send it). On every verification, single or
    #: listed (``VerificationListItem`` carries it too). It answers the same
    #: question the claim answers: it may replace the claim's subject when the
    #: subject is the wrong part, negates the claim when the findings establish
    #: it is false but name no right answer, and is ``None`` when the findings
    #: only find no support. ``assess`` rows carry their own
    #: (``AssessClaim.suggested_rewrite``, with ``suggest_rewrite=True``).
    suggested_rewrite: str | None = None
    sources: list[Source] = Field(default_factory=list)
    audit: Audit = Field(default_factory=Audit)
    created_at: str | None = None
    # Deprecated: use ``completed_at``. Set only when the verification
    # completed on a later UTC day than ``created_at``.
    modified_at: str | None = Field(default=None, json_schema_extra={"deprecated": True})
    #: The address of the verification's page on lenz.io (as distinct from
    #: ``AssessClaim.verification_url``, which is the API endpoint, and
    #: ``Source.url``, which is a cited source). Opens for the account that ran
    #: the check, signed in; anyone with the link can open it when
    #: ``visibility`` is ``"unlisted"``. ``None`` when there is no page, or on
    #: a response from a server that predates the field.
    url: str | None = None
    # Output language (ISO 639-1). Always populated by the server when
    # the SDK is fresh; defaulted to ``'en'`` for resilience against
    # older cached payloads that lack the field.
    language: str = "en"
    #: Warranty state for YOUR account over this analysis.
    #:
    #: ``None`` for two reasons that are NOT "this verdict does not qualify":
    #: Lenz is not operating the warranty, or the call was unauthenticated
    #: (``verifications.get`` accepts anonymous callers, and an anonymous
    #: caller has no account for a warranty to attach to). A verdict that does
    #: not qualify carries the block with ``status="uncovered"`` and the
    #: reasons why.
    coverage: Coverage | None = None
    #: Compact summary of how this verification reached its verdict, or ``None``
    #: when unavailable.
    trace: VerificationTrace | None = None

    @model_validator(mode="before")
    @classmethod
    def _read_newer_shape(cls, data: Any, info: ValidationInfo) -> Any:
        if not _legacy(info):
            return cls._as_sent(data)
        return _deep_check_failure(_fill_modified_at(data))

    @property
    def completed_at(self) -> str | None:
        """When the verification completed. Replaces ``modified_at``, which is
        deprecated and kept (set only when the completion fell on a later UTC
        day than ``created_at``)."""
        return _sent_as(self, "completed_at", _STR)

    @property
    def has_score(self) -> bool:
        """Whether this verification carries a 1-10 ``lenz_score``. ``False``
        on a ``"No Public Record"`` verification, which has none."""
        return self.lenz_score is not None

    @property
    def is_no_public_record(self) -> bool:
        """Whether the check found no public record to weigh the claim
        against (``verdict == "No Public Record"``): a completed check with no
        score, not a failure."""
        return self.verdict == "No Public Record"


def _equal_to_base(model: BaseModel, other: object, base: type[BaseModel]) -> bool | None:
    """Whether ``model`` (a top-level subclass of ``base``) equals ``other``,
    a ``base`` of another class read from the same body; ``None`` when
    ``other`` is not one (pydantic's own comparison decides)."""
    if not isinstance(other, base) or type(other) is type(model):
        return None
    return (
        model.__dict__ == other.__dict__
        and (model.__pydantic_extra__ or {}) == (other.__pydantic_extra__ or {})
        and getattr(model, "__pydantic_private__", None) == getattr(other, "__pydantic_private__", None)
    )


class VerificationResult(Verification, Result):
    """A ``Verification`` a call returned (``verifications.get``): its
    ``http_status`` and ``headers`` are always set. Everything else is
    ``Verification``'s, and it equals a ``Verification`` read from the same
    body (``isinstance(v, Verification)`` holds; ``type(v) is Verification``
    does not). Since 3.2."""

    def __eq__(self, other: object) -> bool:
        same = _equal_to_base(self, other, Verification)
        return super().__eq__(other) if same is None else same

    __hash__ = None  # type: ignore[assignment]


class VerificationListItem(_Lax):
    """Compact item for the verifications list endpoint. Slim shape — no
    ``visibility`` (the detail has it).
    """

    verification_id: str = ""
    claim: str = ""
    #: See ``Verification.verdict`` (:data:`VerificationVerdict`).
    verdict: str = ""
    confidence: str = "low"
    #: ``None`` on a ``"No Public Record"`` verification.
    lenz_score: int | None = None
    # The analysis's key finding (2.6.0). See ``Verification.key_finding``.
    key_finding: str = ""
    executive_summary: str = ""
    # A suggested rewrite of ``claim``. See ``Verification.suggested_rewrite``.
    suggested_rewrite: str | None = None
    created_at: str | None = None
    # Deprecated: use ``completed_at``. See ``Verification.modified_at``.
    modified_at: str | None = Field(default=None, json_schema_extra={"deprecated": True})
    #: The address of the verification's page on lenz.io, or ``None`` when
    #: there is no page. See ``Verification.url``.
    url: str | None = None
    # Output language (ISO 639-1). See ``Verification.language``.
    language: str = "en"

    @model_validator(mode="before")
    @classmethod
    def _read_newer_shape(cls, data: Any, info: ValidationInfo) -> Any:
        if not _legacy(info):
            return cls._as_sent(data)
        return _deep_check_failure(_fill_modified_at(data))

    @property
    def completed_at(self) -> str | None:
        """When the verification completed. Replaces ``modified_at``, which is
        deprecated and kept (set only when the completion fell on a later UTC
        day than ``created_at``)."""
        return _sent_as(self, "completed_at", _STR)

    @property
    def has_score(self) -> bool:
        """Whether this item carries a 1-10 ``lenz_score``. ``False`` on a
        ``"No Public Record"`` verification, which has none."""
        return self.lenz_score is not None

    @property
    def is_no_public_record(self) -> bool:
        """Whether ``verdict == "No Public Record"``: a completed check that
        found no public record to weigh the claim against, with no score."""
        return self.verdict == "No Public Record"


class VerificationList(Result):
    items: list[VerificationListItem] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 20


class Position(_Lax):
    """One place in the text you sent: a claim's passage, or a citation's
    statement.

    ``start`` and ``end`` index the ``text`` you sent, in Unicode code
    points (not UTF-16 units or bytes), half-open: ``text[start:end]`` is
    the passage in Python, ``end`` exclusive. Both are ``None`` when the
    input was a URL: the page is not returned, so there is nothing to index,
    and ``text`` carries the passage instead.

    ``text`` is the passage as it appears in the text. It is ``None`` on a
    citation's ``position``, whose row already carries the ``statement``.
    """

    start: int | None = None
    end: int | None = None
    text: str | None = None


class ClaimLocation(_Lax):
    """Where the submitted text makes one claim.

    ``claim`` is exactly as in the claim list it belongs to
    (``ExtractedClaims.claims``, or a review's ``more_claims``). ``positions`` lists every place the text makes it, in
    text order, at most 10. It is ``None`` only when that claim could not be
    placed; on ``/extract`` every returned claim is placed. On a review's
    ``more_claim_locations``, ``index`` carries the 0-based statement index in
    the parent review (usable as ``review_index`` in ``check(review_id=...)``).
    """

    claim: str = ""
    positions: list[Position] | None = None
    index: int | None = None


#: Alias for :class:`ClaimLocation` on a review's ``more_claim_locations``.
MoreClaimLocation = ClaimLocation


#: The ``ExtractedClaims.status`` values this release knows about:
#:
#:     from lenz_io import ExtractStatus
#:
#: - ``ready`` — claims were found (and, with a ``focus``, at least one matched).
#: - ``not_a_claim`` — the text holds no verifiable factual claim at all.
#: - ``no_match`` — claims were found, but none fall within the ``focus``.
#:
#: A DOCUMENTATION constant, not a guarantee. The model field stays ``str``,
#: because the SDK must not reject a status the server adds after this release
#: was cut — so ``result.status`` will NOT type-check where an
#: ``ExtractStatus`` is expected, and ``result.status == "no_matchh"`` is a
#: perfectly legal comparison. Use it to annotate your own handlers and to
#: enumerate the cases; do not expect it to catch a typo.
#:
#: The Node SDK's ``ExtractStatus`` is a union with an open ``string`` arm, so
#: it behaves the same way at the usage site for the same reason.
ExtractStatus = Literal[
    "ready",
    "not_a_claim",
    "no_match",
]


class ExtractedStatement(_Lax):
    """One checkable statement ``/extract`` found, and with ``locate=True`` its
    ``positions`` in the text."""

    statement: str = ""
    positions: list[Position] | None = None


class ExtractedClaim(ClaimLocation):
    """One claim ``/extract`` found: ``claim``, and with ``locate=True`` its
    ``positions`` in the text (``None`` when the call did not locate, or the
    claims could not be located). Returned by ``ExtractedClaims.claims``."""


class ExtractedClaims(Result):
    """Output of ``POST /extract``.

    ``status`` is one of ``ExtractStatus``: ``ready``, ``not_a_claim``, or —
    when a ``focus`` was given and no claim fell within it — ``no_match``.
    ``no_match`` is a successful answer, not an error: ``statements`` and
    ``claims`` are empty and the unfocused list is never substituted for it.

    ``statements`` lists every statement found, most check-worthy first (one
    entry for one statement). On a call made with ``locate=True`` each carries
    its ``positions`` (the statements that could not be placed are left out,
    and ``status`` is ``"not_a_claim"`` when none is left); they are ``None``
    when ``locate`` was not set or the statements could not be located (the
    list is then returned unfiltered).

    ``claims``, ``claim``, ``identified_claims`` and ``locations`` are kept for
    backwards compatibility.
    """

    # ``"not_a_claim"`` is the 2.x spelling of the API's ``no_checkable_claim``.
    status: str = ""
    # Deprecated: use ``statements[0].statement``.
    claim: str = Field(default="", json_schema_extra={"deprecated": True})
    # Deprecated: use ``statements`` (this is its names, and ``[]`` for one claim).
    identified_claims: list[str] = Field(default_factory=list, json_schema_extra={"deprecated": True})
    # Deprecated: always empty since 2026-09-12. Kept because the server
    # still sends the key.
    candidate_claims: list[str] = Field(default_factory=list, json_schema_extra={"deprecated": True})
    presumed_intent: str = ""
    original_input: str = ""
    # The language the claims are written in (ISO 639-1, e.g. ``de``): the
    # ``language`` you sent, or the one detected for ``language="auto"``
    # (English when the text is short or undetectable). Pass it on to
    # ``assess`` / ``verify`` to keep a chain in one language. ``None`` on a
    # replayed response stored before the API sent it.
    language: str | None = None
    # Deprecated: use ``claims`` (each with its ``positions``).
    locations: list[ClaimLocation] | None = Field(default=None, json_schema_extra={"deprecated": True})

    @model_validator(mode="before")
    @classmethod
    def _read_newer_shape(cls, data: Any, info: ValidationInfo) -> Any:
        if (
            isinstance(data, dict)
            and isinstance(data.get("statements"), list)
            and not isinstance(data.get("claims"), list)
        ):
            data = {
                **data,
                "claims": [
                    {"claim": s.get("statement", ""), "positions": s.get("positions")}
                    for s in data["statements"]
                    if isinstance(s, dict)
                ],
            }
        if not _legacy(info):
            return cls._as_sent(data)
        if not (_is_newer(data, "claims") and isinstance(data["claims"], list)):
            return data
        items = [c for c in data["claims"] if isinstance(c, dict)]
        names = [c.get("claim") if isinstance(c.get("claim"), str) else "" for c in items]
        located = bool(items) and all(c.get("positions") is not None for c in items)
        out = _fill(
            data,
            claim=names[0] if names else "",
            identified_claims=names if len(names) > 1 else [],
            locations=[{"claim": n, "positions": c.get("positions")} for n, c in zip(names, items, strict=True)]
            if located
            else None,
        )
        if out.get("status") == NO_CHECKABLE_CLAIM:
            out["status"] = "not_a_claim"
        return out

    @property
    def statements(self) -> list[ExtractedStatement]:
        """Every statement found, most check-worthy first: always a list (one
        entry for one statement, ``[]`` for none), each with its ``positions``
        when the call located them."""
        sent = _sent_as(self, "statements", _LIST)
        if sent is not None:
            return [
                _as_received(
                    _read_block(self, ExtractedStatement, s, ("statements", i), _context(self)),
                    self,
                    "statements",
                    i,
                )
                for i, s in enumerate(sent)
            ]
        return [ExtractedStatement(statement=c.claim, positions=c.positions) for c in self.claims]

    @property
    def claims(self) -> list[ExtractedClaim]:
        """Every claim found, most check-worthy first: always a list (one entry
        for one claim, ``[]`` for none), each with its ``positions`` when the
        call located them. Replaces ``claim``, ``identified_claims`` and
        ``locations``, which are deprecated and kept."""
        sent = _sent_as(self, "claims", _LIST)
        return [
            _as_received(_read_block(self, ExtractedClaim, c, ("claims", i), _context(self)), self, "claims", i)
            for i, c in enumerate(sent or [])
        ]


ExtractResult = ExtractedClaims
ExtractOut = ExtractedClaims


#: The original shape's ``hint`` on an /assess verdict row that found other
#: claims in its input, and its ``error`` on an input holding no claim.
#: A completed assessment inside a review that found other claims: the one
#: sentence 2.x put in ``hint`` (a failed assessment had none).
_REVIEW_COMPOUND_HINT = "This text holds more than one claim."
_COMPOUND_HINT = "Assessed the main claim only. Send identified_claims as their own items to check the rest."
_NO_CLAIM_ERROR = "No verifiable claim detected"


class SearchedPage(_Lax):
    """A page looked at while assessing a claim: its title and link."""

    title: str = ""
    url: str = ""


class AssessClaim(_Lax):
    """Per-claim entry in an ``AssessResponse.claims`` list.

    Lean shape by design — no model_votes, no panel identity. The
    ``verification_url`` (when present) points at the full
    ``ClaimDetailOut`` payload at ``GET /api/v1/verifications/{id}`` for
    callers that want citations and the full audit trail.

    A row with ``status == "failed"`` could not be given a verdict. On a
    list call it stays in position (one row per item sent), is not charged,
    and says why: ``failure.code`` names the cause and ``failure.hint`` is
    one sentence on what to send next (``error_code`` and ``hint`` are their
    2.x names, deprecated and kept; so is reading ``verdict == "Error"``
    instead of ``status == "failed"``). ``failure.hint`` is the field to
    surface to a human — it is written per cause and stays correct as causes
    are added.

    A vague input is assessed on its most likely reading, which ``claim``
    carries. A compound input is assessed on its main claim; the other
    claims found in it are listed in ``more_claims`` (``identified_claims``,
    deprecated and kept).
    """

    _null_ok = field_validator("verdict", "confidence", "error_code", "hint", mode="wrap")(
        classmethod(_null_reads_unsent)
    )

    claim: str = ""
    # Output language (ISO 639-1). Echoes the language requested on the
    # call, or ``'en'`` when unspecified. Verdict enums always English.
    language: str = "en"
    # ``None`` on a failed row only with ``legacy_aliases=False`` (the
    # default reads ``"Error"`` and ``"low"`` there; the annotation stays
    # ``str`` for 3.x code).
    # "True" | "Mostly True" | "Mixed" | "Mostly False" | "False" | "No Public Record" | "Error"
    verdict: str = ""
    # "high" | "medium" | "low"; never "high" on "No Public Record"
    confidence: str = "low"
    verification_url: str | None = None
    # ``rationale`` is the reasoning of a reviewer who agrees with the panel's
    # verdict. It is a reviewers' note, not a checked source; for sourced
    # evidence, call ``verify``. Read it as optional: an ``"Error"`` row has
    # none, and a response replayed from before the API added it carries no
    # such key.
    rationale: str | None = None
    #: **Deprecated:** always null. Kept so code that reads it keeps working.
    dissent: str | None = None
    # The pages consulted while assessing the claim, as title
    # and link. ``[]`` when there is nothing to show, on a failed row, and on
    # a response replayed from before the API added the key. What they say
    # has not been checked: for sourced evidence, call ``verify``.
    searched_pages: list[SearchedPage] = Field(default_factory=list)
    # The claim with its wrong part corrected, when the request set
    # ``suggest_rewrite=True`` and the check found the claim "False" or
    # "Mostly False" with high confidence. ``None`` when not requested,
    # outside that, when there was no correction to write, and on a response
    # replayed from before the API added the key. Written from the assessment's
    # reasoning and not itself verified: review it, or run it through
    # ``verify``, before using it.
    suggested_rewrite: str | None = None
    # Deprecated: use ``failure.code`` (``"no_checkable_claim"`` where this
    # reads ``"no_claim"``). Only on ``verdict == "Error"`` rows, and the same
    # code as ``failure.code``: 'no_claim' | 'upstream_unavailable' |
    # 'internal' (the 2026-10-11 shape; the earlier 'timeout' and
    # 'framing_failed' read as these two).
    #
    # An OPEN set, deliberately typed ``str`` rather than a Literal: the API
    # may add a cause in a minor version, so branch on the ones you know and
    # fall through on the rest.
    #
    # Resend a row when ``failure.retryable`` is true: 'upstream_unavailable'
    # (a provider was down, the call ran out of its time budget before this
    # item was done — send fewer items per call to make it less likely — or
    # the reviewers did not reach an answer). 'internal' is deterministic, so
    # retrying the same text will not help. 'no_claim' wants a different
    # input; read ``hint``.
    error_code: str | None = Field(default=None, json_schema_extra={"deprecated": True})
    # Deprecated: always empty since 2026-09-12, when the ``ambiguous`` cause
    # that filled it was retired. Kept because the server still sends the key.
    candidate_claims: list[str] = Field(default_factory=list, json_schema_extra={"deprecated": True})
    # Deprecated: use ``more_claims``. Other claims found in the input that
    # were NOT assessed; else empty.
    identified_claims: list[str] = Field(default_factory=list, json_schema_extra={"deprecated": True})
    # Deprecated: use ``failure.hint`` (on a failed row; the sentence on a
    # verdict row that found other claims has no replacement). One sentence on
    # what to send next. Set on every Error row and on a row with a non-empty
    # ``identified_claims``; ``None`` on a plain verdict row.
    hint: str | None = Field(default=None, json_schema_extra={"deprecated": True})

    _keep_null = field_validator("verdict", "confidence", mode="wrap")(_null_as_sent)

    @model_validator(mode="before")
    @classmethod
    def _read_newer_shape(cls, data: Any, info: ValidationInfo) -> Any:
        if not _legacy(info):
            return cls._as_sent(data)
        if not _is_newer(data, "failure"):
            if isinstance(data, dict) and data.get("verdict") is None and data.get("error_code"):
                # The original shape's failed row with a ``null`` verdict
                # (a stored replay): the row 2.x read, ``"Error"`` / ``"low"``.
                return {**data, "verdict": "Error", "confidence": data.get("confidence") or "low"}
            return data
        out = dict(data)
        failed = out.get("status") == "failed"
        if out.get("verdict") is None:
            out["verdict"] = "Error" if failed else ""
        if out.get("confidence") is None:
            out["confidence"] = "low"
        failure = out.get("failure") if isinstance(out.get("failure"), dict) else {}
        more = out.get("more_claims") or []
        if failure:
            hint = failure.get("hint")
        else:
            # A verdict row with other claims found carried this one sentence.
            hint = _COMPOUND_HINT if more else None
        return _fill(
            out,
            error_code=_old_code(failure.get("code"), "no_claim") if failure else None,
            hint=hint,
            identified_claims=more,
        )

    @property
    def status(self) -> str:
        """``"completed"`` (a verdict) or ``"failed"`` (none; see ``failure``).
        Replaces ``verdict == "Error"``, which is deprecated and kept."""
        return _sent_as(self, "status", _STR) or ""

    @property
    def failure(self) -> FailureBlock | None:
        """Why a failed row has no verdict (``None`` on a completed row):
        ``code`` (``no_checkable_claim`` | ``upstream_unavailable`` |
        ``internal`` today, an open set), ``retryable`` and ``hint``, one
        sentence on what to send next. Replaces ``error_code`` and
        ``hint``, which are deprecated and kept."""
        sent = _sent(self, "failure")
        if sent is None:
            return None
        return _as_received(_read_block(self, FailureBlock, sent, ("failure",), _context(self)), self, "failure")

    @property
    def more_claims(self) -> list[str]:
        """Other claims found in the input that were not assessed. Replaces
        ``identified_claims``, which is deprecated and kept."""
        sent = _sent_as(self, "more_claims", _STRS)
        return sent if sent is not None else []


#: The ``AssessResponse.status`` values this release knows about. A
#: documentation constant, like ``ExtractStatus``: the attribute is a ``str``.
#:
#: - ``ok`` — at least one row has a verdict (a list may mix in failed rows).
#: - ``no_checkable_claim`` — the input, or every item, holds nothing that
#:   can be checked.
#: - ``error`` — no row has a verdict, for another reason (see the rows).
AssessStatus = Literal["ok", "no_checkable_claim", "error"]


class AssessResponse(Result):
    """Output of ``POST /assess``.

    Single form (``assess(claim=...)``): ``claims`` is one entry per claim
    found in the input — up to 20, at 1 check each. A text that makes more
    claims than one call checks gets its most check-worthy 20 checked and the
    rest listed in ``more_claims``, unchecked and not charged: send them back with
    ``assess(claims=...)``, 20 a call, to check them. ``error`` is set when
    the input holds no checkable claim.

    List form (``assess(claims=[...])``): exactly one entry per item sent,
    in the order sent. An item that could not be given a verdict is an
    ``"Error"`` row in position (see ``AssessClaim``), never a missing one;
    the top-level ``error`` stays ``None``.

    When ``claims`` is empty (single form), ``status`` is
    ``"no_checkable_claim"`` and ``failure`` says why: the input holds no
    checkable claim (a vague input is assessed on its most likely reading
    instead). The deprecated ``error`` and ``error_code`` (``'no_claim'``)
    keep their 2.x values.
    """

    _null_ok = field_validator("error_code", "error", mode="wrap")(classmethod(_null_reads_unsent))

    claims: list[AssessClaim] = Field(default_factory=list)
    # Deprecated: use ``failure`` / ``status``. The 2.x sentence for an input
    # with no claim.
    error: str | None = Field(default=None, json_schema_extra={"deprecated": True})
    # Deprecated: use ``failure.code`` (``"no_checkable_claim"``).
    error_code: str = Field(default="", json_schema_extra={"deprecated": True})  # '' | 'no_claim'
    # Deprecated: always empty since 2026-09-12. Kept because the server
    # still sends the key.
    candidate_claims: list[str] = Field(default_factory=list, json_schema_extra={"deprecated": True})
    # Single form: the claims found past the ones checked, most check-worthy
    # first; ``[]`` otherwise, on the list form, and from older servers.
    more_claims: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _read_newer_shape(cls, data: Any, info: ValidationInfo) -> Any:
        if not _legacy(info):
            return cls._as_sent(data)
        if not _is_newer(data, "failure"):
            return data
        failure = data.get("failure") if isinstance(data.get("failure"), dict) else None
        if failure is None:
            return data
        return _fill(
            data,
            # The original shape's one sentence for an input with no claim.
            error=_NO_CLAIM_ERROR,
            error_code=_old_code(failure.get("code"), "no_claim") or "",
        )

    @property
    def status(self) -> str:
        """``ok`` (some row has a verdict), ``no_checkable_claim`` (the input,
        or every item, holds nothing checkable) or ``error``. See
        ``AssessStatus``. Replaces ``error`` and ``error_code``, which are
        deprecated and kept."""
        return _sent_as(self, "status", _STR) or ""

    @property
    def failure(self) -> FailureBlock | None:
        """Why the single form has no rows; ``None`` otherwise. Replaces
        ``error`` and ``error_code``, which are deprecated and kept."""
        sent = _sent(self, "failure")
        if sent is None:
            return None
        return _as_received(_read_block(self, FailureBlock, sent, ("failure",), _context(self)), self, "failure")


class TaskAccepted(_Lax):
    """Returned by ``POST /verify`` and per item of ``POST /verify/batch``."""

    task_id: str = ""
    #: **Deprecated**, use :attr:`claim`.
    claim_text: str = Field(default="", json_schema_extra={"deprecated": True})

    @model_validator(mode="before")
    @classmethod
    def _read_newer_shape(cls, data: Any, info: ValidationInfo) -> Any:
        if not _legacy(info):
            return cls._as_sent(data)
        if _is_newer(data, "claim"):
            return _fill(data, claim_text=data["claim"])
        return data

    @property
    def claim(self) -> str:
        """The item's claim on a batch or select receipt (``""`` on a single
        ``verify`` receipt). Replaces ``claim_text``, which is deprecated and
        kept."""
        return _sent_as(self, "claim", _STR) or ""

    @property
    @deprecated("It is no longer sent; use `task_id` to poll.", category=None)
    def chain_id(self) -> str:
        """Deprecated: no longer sent. An internal correlation id the 2.x
        response shape sent on a ``verify`` receipt; ``""`` now. It cannot be
        polled: use ``task_id``."""
        return _sent_as(self, "chain_id", _STR) or ""


class TaskAcceptedResult(TaskAccepted, Result):
    """The ``TaskAccepted`` receipt ``verify`` returns: its ``http_status``
    and ``headers`` are always set. Everything else is ``TaskAccepted``'s,
    and it equals a ``TaskAccepted`` read from the same body
    (``isinstance`` holds; ``type(r) is TaskAccepted`` does not). Since
    3.2."""

    def __eq__(self, other: object) -> bool:
        same = _equal_to_base(self, other, TaskAccepted)
        return super().__eq__(other) if same is None else same

    __hash__ = None  # type: ignore[assignment]


class BatchAccepted(Result):
    batch_id: str = ""
    items: list[TaskAccepted] = Field(default_factory=list)


class CancelResult(Result):
    """Returned by ``POST /verify/{task_id}/cancel`` (``Lenz.cancel``).

    ``cancelled`` is ``True`` whenever the run is cancelled, by this call or an
    earlier one (so a repeated or retried cancel answers ``True``); ``status``
    is then ``"cancelled"``. It is ``False`` when the run is not cancelled:
    ``status`` is its status, normally ``"completed"`` (the verification
    exists and was charged as usual) or ``"failed"``; a task that ``select``
    already resolved answers ``False`` with ``"needs_input"``. The call answers
    200 either way.
    """

    task_id: str = ""
    cancelled: bool = False
    status: str = ""


class Progress(_Lax):
    """Where a running verification has got to. Advisory — never results.

    ``step`` is a stage name such as ``starting`` / ``framing`` /
    ``research`` / ``adjudication`` (the panel review) / ``conclusion``;
    a server may also report the retired ``debate`` stage, so treat it as an
    open string. ``index`` is the 1-based stage
    position (0 while ``starting``) out of ``total``; read ``total`` off the
    response rather than hard-coding it. ``poll_after_seconds`` is how long
    to wait before looking again — :meth:`Lenz.verify_and_wait` honours it
    for you. ``elapsed_seconds`` is how long the run has been going, a
    measurement rather than an estimate of what is left.

    ``index`` is stage POSITION, not elapsed work: the stages are uneven, so
    a bar driven by it sits on ``research`` for roughly half the run.

    ``step`` stays a plain ``str``, not a ``Literal`` — an SDK that
    hard-rejects a stage name the server adds later is worse than one that
    passes it through.

    This was a plain ``dict`` up to 2.10.0. The mapping methods below keep
    ``p["step"]``, ``"step" in p``, ``p.keys()`` and ``dict(p)`` working; they
    are deprecated and will be removed in a future major release. Use
    attributes.
    """

    step: str = ""
    index: int | None = None
    total: int | None = None
    elapsed_seconds: int | None = None
    poll_after_seconds: int | None = None

    # ── dict compatibility shim (deprecated, to be removed in a future major) ──
    #
    # `.get()` alone would have been the worst option available: the
    # changelog would say "minor", the shim would look like it handled
    # compatibility, and a caller doing `progress["step"]` would find out in
    # production. `dict` has four access patterns; support all of them.

    # Everything routes through model_dump() rather than getattr, so the key
    # set is the FIELDS (plus any extras the server sent) — `"model_dump" in
    # progress` must not answer True.

    def __getitem__(self, key: str) -> Any:
        return self.model_dump()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.model_dump().get(key, default)

    def __contains__(self, key: object) -> bool:
        return key in self.model_dump()

    def keys(self) -> KeysView[str]:
        return self.model_dump().keys()

    def values(self) -> ValuesView[Any]:
        return self.model_dump().values()

    def items(self) -> ItemsView[str, Any]:
        return self.model_dump().items()


#: A failed poll's original ``error`` sentence, for the codes that had a fixed
#: one.
_STATUS_ERRORS = {
    "cancelled": "Cancelled.",
    "task_stuck": "The task was never completed and has been marked failed.",
    "task_error": "Pipeline failed.",
    "not_a_claim": "Not a verifiable claim.",
}


def _original_status_error(code: Any, detail: Any) -> Any:
    """A failed poll's original ``error``: the code's fixed sentence, else
    "Pipeline stopped at: <code>" (a running check's form; one read back from
    storage said "Pipeline stopped: <code>."). The newer shape's sentence when
    there is no code."""
    if isinstance(code, str) and code:
        return _STATUS_ERRORS.get(code, f"Pipeline stopped at: {code}")
    return detail


#: The failure block of a task cancelled elsewhere, which the API sends with
#: no block: what 2.x read for a run cancelled while running.
_CANCELLED_TASK_FAILURE: dict[str, Any] = {
    "code": "cancelled",
    "detail": "Cancelled.",
    "hint": None,
    "failure_class": "cancelled",
    "retryable": False,
    "docs_url": "https://lenz.io/docs/errors#cancelled",
}


class TaskStatus(Result):
    """Returned by ``GET /verify/status/{task_id}``."""

    _null_ok = field_validator(
        "reason", "hint", "progress", "claims", "docs_url", "error", "failure_class", "failure_reason", mode="wrap"
    )(classmethod(_null_reads_unsent))

    # processing | needs_input | completed | failed | cancelled. ``cancelled``
    # is a task stopped elsewhere (the website's Stop button, another
    # process): its own status since API version 2026-10-11, which the
    # original shape said as ``failed`` with ``failure_class`` ``cancelled``.
    status: str = ""
    # Echoed on every shape since 2026-09, so a caller polling several
    # verifications in one loop can tell the replies apart. ``""`` from
    # older servers.
    task_id: str = ""
    # Populated when status == 'needs_input': 'multi_claim'.
    reason: str = ""
    # One sentence on what was unclear and how to resolve it. Set on a
    # ``multi_claim`` ``needs_input`` and on a ``failed`` with
    # ``failure_reason == "not_a_claim"``; ``""`` otherwise and from older
    # servers.
    hint: str = ""
    # Present on ``processing``; an empty ``Progress`` on every other status
    # (the server omits the key entirely there since 2026-09).
    progress: Progress = Field(default_factory=lambda: Progress())
    result: Verification | None = None
    # needs_input branches
    claims: list[CandidateClaim] = Field(default_factory=list)
    # Deprecated, both always empty: the API no longer sends them, and
    # ``reason`` is only ever ``multi_claim``. Kept so code that reads them
    # keeps working; they are deprecated and kept. Marked deprecated in
    # the JSON schema only, so reading them does not warn.
    candidates: list[str] = Field(default_factory=list, json_schema_extra={"deprecated": True})
    similar_claims: list[dict[str, Any]] = Field(default_factory=list, json_schema_extra={"deprecated": True})
    # failure branches. Deprecated: ``error``, ``failure_reason``,
    # ``failure_detail``, ``failure_class``, ``retryable`` and ``docs_url``
    # below are the 2.x flat fields of a failed run; read ``failure`` instead
    # (``failure.detail``, ``.code``, ``.failure_class``, ...). ``error`` keeps
    # its 2.x sentence; ``failure_detail`` is always empty, with no
    # replacement.
    error: str = Field(default="", json_schema_extra={"deprecated": True})
    failure_reason: str = Field(default="", json_schema_extra={"deprecated": True})
    failure_detail: str = Field(default="", json_schema_extra={"deprecated": True})
    # WHY it failed — the closed set is ``FailureClass`` (import it for
    # exhaustive matching). The annotation stays ``str`` on purpose: a
    # ``Literal`` here would make an unknown class the server adds later a
    # hard ValidationError, and every other field on this model is lax.
    # Rows predating 2026-08 omit this and ``retryable`` (the derived retry
    # signal — true iff ``upstream_unavailable``).
    failure_class: str = Field(default="", json_schema_extra={"deprecated": True})
    retryable: bool | None = Field(default=None, json_schema_extra={"deprecated": True})
    # Where this ``failure_class`` is explained. ``""`` from older servers.
    docs_url: str = Field(default="", json_schema_extra={"deprecated": True})

    @model_validator(mode="before")
    @classmethod
    def _read_newer_shape(cls, data: Any, info: ValidationInfo) -> Any:
        if not _legacy(info):
            return cls._as_sent(data)
        if isinstance(data, dict) and data.get("status") == "cancelled" and not isinstance(data.get("failure"), dict):
            # A task cancelled elsewhere: its own status, with no failure
            # block. The 2.x fields read what the original shape said of it.
            return _fill(
                data,
                error=_STATUS_ERRORS["cancelled"],
                failure_reason="cancelled",
                failure_class="cancelled",
                retryable=False,
                docs_url="https://lenz.io/docs/errors#cancelled",
            )
        if not _is_newer(data, "failure") or not isinstance(data["failure"], dict):
            return data
        failure = data["failure"]
        reason = _old_code(failure.get("code"), "not_a_claim")
        values = {
            "error": _original_status_error(reason, failure.get("detail")),
            "failure_reason": reason,
            "failure_class": failure.get("failure_class"),
            "retryable": failure.get("retryable"),
            "docs_url": failure.get("docs_url"),
            "hint": failure.get("hint"),
        }
        # ``None`` reads as the original field's empty value.
        return _fill(data, **{k: ("" if v is None and k != "retryable" else v) for k, v in values.items()})

    @property
    def failure(self) -> FailureBlock | None:
        """On ``failed``: why. ``code`` is the cause (an open set; today
        ``no_checkable_claim`` | ``upstream_unavailable`` | ``internal`` |
        ``cancelled``, and a server older than that change may send finer
        ones), ``detail`` one sentence on
        what happened, ``failure_class`` / ``retryable`` / ``hint`` /
        ``docs_url``. ``None`` on other statuses. Replaces ``error``,
        ``failure_reason``, ``failure_detail``, ``failure_class``,
        ``retryable``, ``docs_url`` and ``hint`` on a failure, which are
        deprecated and kept.

        On ``cancelled`` with no block sent: the block 2.x read for a run
        cancelled while running (``code`` and ``failure_class``
        ``cancelled``, ``detail`` "Cancelled.", not retryable)."""
        sent = _sent(self, "failure")
        if sent is None and self.status == "cancelled" and self._legacy_aliases:
            sent = _CANCELLED_TASK_FAILURE
        if sent is None:
            return None
        # A verification spelled "nothing checkable" ``not_a_claim``.
        if not self._legacy_aliases:
            return _as_received(_read_block(self, FailureBlock, sent, ("failure",), _context(self)), self, "failure")
        return _as_received(_read_block(self, FailureBlock, _verification_failure(sent), ("failure",)), self, "failure")


class BatchItemResult(_Lax):
    """Per-item outcome from :meth:`Lenz.verify_batch_and_wait`.

    A client-side composition type — NOT a wire shape (the server never emits
    it, so it has no contract fixture). One entry per task that
    ``POST /verify/batch`` returned, in input order.

    ``status`` is a client-side rollup:

    - ``completed``    — ``verification`` is set (and ``status_detail`` carries the raw poll).
    - ``needs_input``  — paused for caller input; inspect ``status_detail`` (reason / claims).
    - ``failed``       — terminal failure (or completed-without-result), or cancelled elsewhere
      (``status_detail.status`` is then ``cancelled``); ``status_detail`` carries the diagnostic.
      An item whose poll could never succeed is ``failed`` with ``status_detail`` ``None``: a verification
      removed by its account's retention period (HTTP 410), a task id nothing was found under (404), an
      answer in another API version, or (since 3.2) an answer this release cannot read whose ``status``
      says the run ended. Its ``error`` is then that error.
    - ``timeout``      — the deadline elapsed before this task reached a terminal state; ``status_detail`` is ``None``.
    """

    task_id: str = ""
    #: **Deprecated**, use :attr:`claim`.
    claim_text: str = Field(default="", json_schema_extra={"deprecated": True})
    status: Literal["completed", "needs_input", "failed", "timeout"]
    verification: Verification | None = None
    status_detail: TaskStatus | None = None

    @property
    def claim(self) -> str:
        """The item's claim. Replaces ``claim_text``, which is deprecated and
        kept."""
        return self.claim_text

    @property
    def raw(self) -> dict[str, Any] | None:
        """``None``: the SDK builds this result, it is not read from a
        response. ``verification.raw`` and ``status_detail.raw`` are the
        bodies it was built from. Since 3.2."""
        return None

    #: The error that ended this item's polling (see ``error``).
    _error: Exception | None = PrivateAttr(default=None)

    @property
    def error(self) -> Exception | None:
        """On a ``failed`` item with no ``status_detail``: the error its poll
        ended with (a ``LenzGoneError``, a ``LenzNotFoundError``, a
        ``LenzApiVersionError`` or a ``LenzInvalidResponseError``). On a
        ``failed`` item whose poll said ``completed`` with no ``result``
        (``status_detail`` is that poll): a ``LenzInvalidResponseError``, the
        run ended but its result cannot be read. ``None`` otherwise. Not part
        of ``model_dump()``. Since 3.2."""
        return self._error


class UsageCredits(_Lax):
    """The account's credit balance — the one pool every capability spends.

    Every billable call debits this pool at the weight in :attr:`Usage.costs`.
    The unit is a check (the wire keeps the name ``credits``): one fact
    check per statement, one per checked citation, a math, visual, logic, or
    reference check only when it surfaces an issue, a standalone ``/extract`` that
    returns statements, a legacy ``/verify`` or ``/assess`` call; cache hits
    cost 0. Two buckets: the monthly allowance for the current plan, which
    resets at ``resets_at``, and non-expiring ``extra`` credits from grants and
    top-ups, spent only once the allowance is gone. ``remaining`` covers both
    and is what a call is checked against. ``bonus`` is the deprecated old
    name of ``extra``, the same number, kept for existing code.

    Servers predating the credit pool (before 2026-08-29) don't send this block
    at all, and it then reads as all-zero — check ``usage.credits.total``
    before trusting the balance.
    """

    total: int = 0
    used: int = 0
    remaining: int = 0
    #: The non-expiring part of ``remaining``: credits from grants and top-ups,
    #: spent only once the monthly allowance is gone.
    extra: int = 0
    #: **Deprecated** old name of :attr:`extra`, the same number, kept for
    #: existing code. Reading it emits a ``DeprecationWarning``; it stays in
    #: ``model_dump()`` output (unwarned) for as long as the server sends it.
    #: ``None`` with ``legacy_aliases=False`` unless the server sent it.
    bonus: int = Field(
        default=0,
        deprecated=(
            "UsageCredits.bonus is deprecated; use `extra` — the same number, the non-expiring part of the balance."
        ),
    )
    resets_at: str | None = None

    _keep_null = field_validator("bonus", mode="wrap")(_null_as_sent)

    @model_validator(mode="after")
    def _unsent_bonus(self, info: ValidationInfo) -> Any:
        # The alias the SDK would derive reads None, not a number nobody sent.
        return _unsent_as_none(self, info, "bonus")

    @model_validator(mode="before")
    @classmethod
    def _mirror_extra_and_bonus(cls, data: Any, info: ValidationInfo) -> Any:
        """Fill the deprecated ``bonus`` from ``extra``, the one number the
        current response shape sends."""
        if not _legacy(info):
            return cls._as_sent(data)
        if isinstance(data, dict) and data.get("extra") is not None and data.get("bonus") is None:
            return {**data, "bonus": data["extra"]}
        return data


class UsageCapacity(_Lax):
    """DEPRECATED. One capability's share of the pool, in that capability's unit.

    Deprecated, together with the per-block ``credits`` alias, and kept for
    existing code (computed from the pool when a response leaves the block
    out). Read :attr:`Usage.credits` and :attr:`Usage.costs` and do the division —
    it is the same one this block does::

        remaining = u.credits.remaining // u.costs[capability]
        total     = u.credits.total     // u.costs[capability]
        used      = total - remaining

    Two capabilities at the same price emit identical objects because there is
    one balance behind all of them, not a per-capability allowance.

    These are **projections, not allowances**. Every billable capability draws
    on the single balance in :attr:`Usage.credits`, at the weight in
    :attr:`Usage.costs`; this block answers "how many ``/verify`` calls could I
    still make if I spent everything on them". Spending on any capability moves
    every block, and the division floors — a block with weight 2 would tick
    once per 2 checks spent anywhere.

    - ``quota_*``  — the monthly allowance projected into this unit; resets
      every period (see :attr:`Usage.quota_resets_at`). ``quota_used`` is
      derived as ``quota_total - quota_remaining``, so ``quota_used +
      quota_remaining == quota_total`` always holds.
    - ``bonus``    — :attr:`UsageCredits.extra`, the non-expiring part of the
      balance, in this unit (``extra // cost``).

    ``remaining`` is the usable capacity across both buckets.
    """

    quota_used: int = 0
    quota_total: int = 0
    quota_remaining: int = 0
    bonus: int = 0
    #: **Deprecated** alias of :attr:`bonus`, kept for existing code. It never
    #: meant the credit pool — before the pool existed it meant this
    #: capability's one-off top-up balance, which is exactly what ``bonus``
    #: reports. Reading it emits a ``DeprecationWarning``; it stays in
    #: ``model_dump()`` output (unwarned) for as long as the server sends it.
    #: ``None`` with ``legacy_aliases=False`` unless the server sent it.
    credits: int = Field(
        default=0,
        deprecated=(
            "UsageCapacity.credits is deprecated; "
            "use `bonus` — the same number, this capability's non-expiring top-up "
            "balance. The credit pool itself is `Usage.credits`."
        ),
    )
    remaining: int = 0

    _keep_null = field_validator("credits", mode="wrap")(_null_as_sent)

    @model_validator(mode="after")
    def _unsent_credits(self, info: ValidationInfo) -> Any:
        return _unsent_as_none(self, info, "credits")

    @model_validator(mode="before")
    @classmethod
    def _mirror_bonus_and_credits(cls, data: Any, info: ValidationInfo) -> Any:
        """Fill the deprecated ``credits`` alias from ``bonus``: the blocks are
        computed from the pool, so they carry only ``bonus``."""
        if not _legacy(info):
            return cls._as_sent(data)
        if isinstance(data, dict) and data.get("bonus") is not None and data.get("credits") is None:
            return {**data, "credits": data["bonus"]}
        return data


class UsageExtract(_Lax):
    """Daily ``/extract`` call counter — the 1,000-calls/day account cap
    (standalone extractions returning ≥1 uncached statement also spend 1
    check from :attr:`Usage.credits`)."""

    calls_today: int = 0
    daily_limit: int = 0
    unlimited: bool = False


#: The per-capability blocks the original /me/usage carried, with the price
#: each is projected at when a response publishes none (or prices it at 0):
#: 1 check each. (``ask`` is retired; ``Usage.ask`` stays default-empty
#: unless the server itself sent an ``ask`` block.)
_BLOCK_COSTS = (("verify", 1), ("assess", 1))


class Usage(Result):
    """Returned by ``GET /me/usage`` — the account's balance and what it buys.

    ``credits`` is the balance in checks and ``costs`` is the price list
    (checks per call, keyed by capability); the wire keeps the ``credits``
    name. The deprecated ``verify`` / ``ask`` / ``assess`` blocks are
    **projections** of that one pool into each capability's unit — they all
    describe the same balance, and spending on one moves all of them.

    A standalone ``extract`` costs 1 check when it returns at least one
    statement and is not served from cache (0 otherwise), and is also
    bounded by a per-account daily cap that rejects with 429.

    ``costs`` names capabilities, one entry each, at the default price.
    :attr:`cost_options` (parameter-dependent prices) is sent only on API
    version ``2026-05-13``.
    """

    _null_ok = field_validator("verify", "ask", "assess", mode="wrap")(classmethod(_null_reads_unsent))

    #: The tier slug — ``"free"`` | ``"plus"`` | ``"pro"`` | ``"scale"``.
    #: This is the field to branch on; it is stable. The Pro plan's slug was
    #: ``"developer"`` until 2026-09-15.
    plan: str = ""
    #: The same tier as display copy (``"Pro"``). Separate from
    #: :attr:`plan` on purpose: this one is copy and may be reworded, so
    #: comparing against it will break on a rename that ought to be free.
    #: Empty on servers predating this field — fall back to :attr:`plan`.
    plan_label: str = ""
    #: **Deprecated**, use :attr:`UsageCredits.resets_at` (``credits.resets_at``).
    quota_resets_at: str | None = Field(default=None, json_schema_extra={"deprecated": True})
    #: The credit balance — the authoritative number. Empty on older servers.
    credits: UsageCredits = Field(default_factory=UsageCredits)
    #: Checks per call, keyed by CAPABILITY, at its default price, for
    #: example ``{"verify": 1, "assess": 1, "citation": 1, "math": 1,
    #: "visual": 1, "logic": 1, "reference": 1, "extract": 1}``. Empty on older
    #: servers. Read the weight from here rather than hard-coding it — new
    #: keys appear without an SDK release, and the SDK never rewrites the
    #: server's own key names.
    #:
    #: Contains capability names and nothing else. Prices that depend on a
    #: request parameter are in :attr:`cost_options`.
    costs: dict[str, int] = Field(default_factory=dict)
    #: **Legacy**: sent only on API version ``2026-05-13``; empty on
    #: ``2026-10-11`` and on servers predating the field. Prices that depend
    #: on a request PARAMETER, nested capability → parameter → value, e.g.
    #: ``{"verify": {"depth": {"standard": 1, "low": 1}}}``. Every
    #: capability here also appears in :attr:`costs`, so reading only
    #: ``costs`` is never wrong.
    #:
    #: A verdict served from your account's own cache costs 0. The ``depth``
    #: echoed on a completed verification is what the verdict was PRODUCED
    #: with, so it can read ``standard`` on a ``low`` request.
    cost_options: dict[str, dict[str, dict[str, int]]] = Field(default_factory=dict)
    #: DEPRECATED, kept for existing code. Derive from :attr:`credits` and
    #: :attr:`costs` instead::
    #:
    #:     left = u.credits.remaining // u.costs["verify"]
    #: ``None`` with ``legacy_aliases=False`` unless the server sent the block.
    verify: UsageCapacity = Field(default_factory=UsageCapacity, json_schema_extra={"deprecated": True})
    #: DEPRECATED, kept for existing code. See :attr:`verify`.
    ask: UsageCapacity = Field(default_factory=UsageCapacity, json_schema_extra={"deprecated": True})
    #: DEPRECATED, kept for existing code. See :attr:`verify`.
    assess: UsageCapacity = Field(default_factory=UsageCapacity, json_schema_extra={"deprecated": True})
    extract: UsageExtract = Field(default_factory=UsageExtract)
    # Whether this key has a webhook signing secret provisioned. ``POST /verify``
    # with a ``webhook_url`` is rejected without one, so callers that rely on
    # webhook delivery can check this up front. Reports existence only — the
    # secret value is never exposed here (shown once at rotation, never again).
    # Defaults to ``False`` on servers predating this field.
    has_webhook_secret: bool = False

    _keep_null = field_validator("verify", "ask", "assess", mode="wrap")(_null_as_sent)

    @model_validator(mode="after")
    def _unsent_blocks(self, info: ValidationInfo) -> Any:
        # The per-capability blocks are 2.x projections of the pool: None
        # unless the server sent them.
        return _unsent_as_none(self, info, "verify", "ask", "assess")

    @model_validator(mode="before")
    @classmethod
    def _read_newer_shape(cls, data: Any, info: ValidationInfo) -> Any:
        """The newer shape sends the pool and the prices but not the
        deprecated per-capability blocks: compute them exactly as the server
        did, and ``quota_resets_at`` from ``credits.resets_at``."""
        if not _legacy(info):
            return cls._as_sent(data)
        if not (isinstance(data, dict) and isinstance(data.get("credits"), dict)):
            return data
        credits, costs = data["credits"], data.get("costs")

        def _int(value: Any) -> int:
            return value if isinstance(value, int) and not isinstance(value, bool) else 0

        out = _fill(data, quota_resets_at=credits.get("resets_at"))
        if not isinstance(costs, dict):
            costs = {}
        total, remaining = _int(credits.get("total")), _int(credits.get("remaining"))
        extra = _int(credits.get("extra"))
        for capability, default_cost in _BLOCK_COSTS:
            if capability in out:
                continue
            # At the price the body publishes; a capability it leaves out (or
            # prices at 0) at the price the blocks always used.
            cost = _int(costs.get(capability)) or default_cost
            quota_total, left = total // cost, remaining // cost
            out[capability] = {
                "quota_used": max(0, quota_total - left),
                "quota_total": quota_total,
                "quota_remaining": left,
                "bonus": extra // cost,
                "remaining": left,
            }
        return out


# ── /review ──────────────────────────────────────────────────────────────
#
# ``POST /review`` reads a draft, gives every claim an initial assessment, sends the
# ones that look wrong or uncertain through full verification, and hands back the
# issues. ``GET /reviews/{review_id}`` answers one of two views over one
# envelope: ``ReviewFull`` (every claim, ``claims``) and ``ReviewIssues``
# (``?view=issues``, without ``claims``).
#
# Every enum-shaped field below is a plain ``str``, never a ``Literal``: the API
# may add a status, a disposition or an error code in a minor version, and a
# released SDK must pass it through rather than reject the whole review.


class ReviewStarted(Result):
    """Returned by ``POST /review`` (HTTP 202).

    ``status`` is always ``"queued"``: the acceptance receipt, not the current
    state. Read the review with ``client.get_review(review_id)``.
    """

    review_id: str = ""
    status: str = "queued"
    kept: bool | None = None

    #: Whether a 409 ``idempotency_conflict`` naming the review settled the call.
    _settled_by_conflict: bool = PrivateAttr(default=False)

    @property
    def settled_by_conflict(self) -> bool:
        """``True`` when this receipt is a 409 ``idempotency_conflict`` that
        named the review (a resend with the same key landed while the first
        submit's review was being created: this call started it, and
        ``http_status`` is 409); ``False`` on the usual 202 receipt. Not part
        of ``model_dump()``. Since 3.2."""
        return self._settled_by_conflict


FileInput: TypeAlias = str | os.PathLike[str] | bytes | BinaryIO


class ReviewEscalateInput(TypedDict, total=False):
    verdicts: list[str]
    confidence: list[str]
    max_verifications: int
    #: Deprecated silent no-op retained for 4.x compatibility; not sent on the wire.
    depth: str
    max_assessments: int
    max_citations: int
    suggest_edits: bool


ReviewExportFormat = Literal["docx"]


@dataclass(slots=True)
class ReviewExport:
    """Binary document exported from a completed review."""

    data: bytes = field(repr=False)
    filename: str
    content_type: str
    format: str
    source: str | None = None
    http_status: int = 200


class FailureBlock(_Lax):
    """Why a review, or one claim's work inside it, failed.

    The same fields a failed ``GET /verify/status`` carries: ``code``
    is the specific cause (an open set: ``no_checkable_claim``,
    ``page_unreadable``, ``upstream_unavailable``, ``internal``, ``cancelled``,
    ``no_citations``, ``insufficient_credits``; ``failure_reason`` is its 2.x name,
    deprecated and kept, spelling "nothing checkable" ``no_claim`` or
    ``not_a_claim``), ``failure_class`` the closed
    :data:`FailureClass`, ``retryable`` whether resending the same request can
    help, ``hint`` one sentence on what to do next and ``docs_url`` where the
    class is explained.
    """

    #: **Deprecated**, use :attr:`code`.
    failure_reason: str | None = Field(default="", json_schema_extra={"deprecated": True})
    failure_class: str | None = ""
    retryable: bool | None = None
    hint: str | None = None
    docs_url: str | None = ""

    @model_validator(mode="before")
    @classmethod
    def _read_newer_shape(cls, data: Any, info: ValidationInfo) -> Any:
        if not _legacy(info):
            return cls._as_sent(data)
        if _is_newer(data, "code"):
            return _fill(data, failure_reason=_old_code(data["code"], "no_claim"))
        return data

    @property
    def code(self) -> str | None:
        """The cause, an open set (``no_checkable_claim``, ``timeout``, ...).
        Replaces ``failure_reason``, which is deprecated and kept (it spells
        "nothing checkable" ``no_claim``)."""
        sent = _sent_as(self, "code", _STR)
        return sent if sent is not None else _new_code(self.failure_reason)

    @property
    def detail(self) -> str | None:
        """One sentence on what happened; ``None`` from the original shape."""
        return _sent_as(self, "detail", _STR)


def _verification_failure(failure: Any) -> Any:
    """A newer-shape ``failure`` block of a verification, with the original
    spelling of "nothing checkable" (``not_a_claim``) in ``failure_reason``."""
    if isinstance(failure, dict) and _is_newer(failure, "code"):
        return _fill(failure, failure_reason=_old_code(failure["code"], "not_a_claim"))
    return failure


def _deep_check_failure(data: Any) -> Any:
    """A newer-shape ``failure`` block of a verification inside a review: its
    "nothing checkable" was ``not_a_claim`` (an assessment's and the review's
    own, ``no_claim``, which ``FailureBlock`` reads by default)."""
    failure = data.get("failure") if isinstance(data, dict) else None
    if isinstance(failure, dict) and _is_newer(failure, "code"):
        return {**data, "failure": _fill(failure, failure_reason=_old_code(failure["code"], "not_a_claim"))}
    return data


class EscalationPolicy(_Lax):
    """Which assessed claims escalate to full verification, as the review RESOLVED it.

    A claim is escalated to verification when its initial verdict is in ``verdicts`` (by
    default ``False``, ``Mostly False``, ``Mixed`` and ``No Public Record``) OR
    its confidence band is in ``confidence``, within the review's
    ``max_checks`` budget (``max_verifications`` on legacy requests). When
    ``supplied_sources`` are provided, claims contradicted by
    a supplied source are also escalated (``matched_rules`` includes ``"verdict"``).
    ``max_assessments`` is how many of the draft's claims, most check-worthy
    first, got an initial assessment.
    """

    verdicts: list[str] = Field(default_factory=list)
    confidence: list[str] = Field(default_factory=list)
    max_assessments: int = 20
    max_verifications: int = 5
    #: **Deprecated** no-op retained for 4.x compatibility; the server always
    #: runs standard depth.
    depth: str = "standard"
    max_checks: int | None = None
    #: How many of the draft's citations the review checks; ``0`` (or
    #: ``None`` from an older server) when it checks none.
    max_citations: int | None = None
    #: Whether the review computes suggested edits (``False`` from an older
    #: server).
    suggest_edits: bool = False


class Escalation(_Lax):
    """Why a claim did, or did not, escalate to full verification.

    ``matched_rules`` lists the rules the assessment matched (``verdict``,
    ``confidence``, both, or neither); when ``supplied_sources`` are provided,
    claims contradicted by a supplied source also include ``"verdict"``.
    ``disposition`` says what happened:
    ``planned`` (full verification was planned), ``not_selected`` (no rule matched), ``cap``
    (matched, but ``max_verifications`` was reached), ``credits`` (matched,
    but the balance ran out) or ``account_cap`` (matched, but the account's
    allowance of concurrent verifications was reached). To verify the
    ``cap`` rows yourself, send their claims to ``verify_batch_and_wait``.
    """

    matched_rules: list[str] = Field(default_factory=list)
    disposition: str = ""


class ReviewAssessmentCounts(_Lax):
    completed: int = 0
    failed: int = 0


class ReviewVerificationCounts(_Lax):
    planned: int = 0
    completed: int = 0
    failed: int = 0


class ReviewCitationCheckCounts(_Lax):
    """Three disjoint counts over the citation rows. ``checked``: a finding
    other than ``unchecked``. ``unchecked``: could not be checked, for a
    reason of the page or the draft. ``failed``: no finding, for a reason of
    ours. A row still running is in none of the three."""

    checked: int = 0
    unchecked: int = 0
    failed: int = 0


class ReviewSummary(_Lax):
    """Counts over the review. A count is ``None`` until what it counts is
    known (``claims_selected`` before the draft has been read).

    **Deprecated** in favor of :attr:`ReviewFull.stats`,
    :attr:`ReviewIssues.stats`, :attr:`ReviewListItem.stats`,
    :attr:`ReviewEnvelope.warnings`, and :attr:`ReviewEnvelope.unchecked`;
    retained for backward compatibility.

    The ``citation*`` counts are ``None`` (``citation_issues`` 0) on a review
    that did not ask for the citation check."""

    claims_selected: int | None = None
    #: The resolved ``max_assessments``.
    claim_limit: int = 20
    #: **Deprecated**, use :attr:`claim_limit_exceeded`. The draft held at
    #: least ``claim_limit`` claims: more MAY exist.
    claim_limit_reached: bool | None = Field(default=None, json_schema_extra={"deprecated": True})
    #: The text was cut at 50,000 characters.
    input_truncated: bool = False
    assessments: ReviewAssessmentCounts | None = None
    verifications: ReviewVerificationCounts | None = None
    issues: int = 0
    #: Citations found in the draft (exact; each use counts). A reference with
    #: no URL or DOI counts when it gives authors, a year and a title.
    citations_found: int | None = None
    #: How many of them the review checks: the first, in the draft's order.
    citations_selected: int | None = None
    #: The resolved ``max_citations``.
    citation_limit: int | None = None
    #: **Deprecated**, use :attr:`citation_limit_exceeded`.
    #: ``citations_found`` is over ``citation_limit``.
    citation_limit_reached: bool | None = Field(default=None, json_schema_extra={"deprecated": True})
    citation_checks: ReviewCitationCheckCounts | None = None
    #: ``len(citation_issues)``.
    citation_issues: int = 0
    #: Why the citation check was asked for and did not run: ``url_input``
    #: (the draft was one URL), ``insufficient_credits`` or ``switched_off``.
    #: An open set.
    citations_skipped: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _read_newer_shape(cls, data: Any, info: ValidationInfo) -> Any:
        if not _legacy(info):
            return cls._as_sent(data)
        if not _is_newer(data, "claim_limit_exceeded"):
            return data
        found, limit = data.get("claims_found"), data.get("claim_limit", 20)
        reached = found >= limit if isinstance(found, int) and isinstance(limit, int) else None
        return _fill(data, claim_limit_reached=reached, citation_limit_reached=data.get("citation_limit_exceeded"))

    @property
    def claims_found(self) -> int | None:
        """How many claims the draft holds; ``None`` until read, and from the
        original response shape, which does not send it."""
        return _sent_as(self, "claims_found", _INT)

    @property
    def claim_limit_exceeded(self) -> bool | None:
        """Some of the draft's claims were left out (they are in
        ``more_claims``). ``None`` from the original response shape, which
        says only that the limit was reached: read ``more_claims`` there."""
        return _sent_as(self, "claim_limit_exceeded", _BOOL)

    @property
    def citation_limit_exceeded(self) -> bool | None:
        """``citations_found`` is over ``citation_limit``: some were left out."""
        sent = _sent_as(self, "citation_limit_exceeded", _BOOL)
        return sent if sent is not None else self.citation_limit_reached


class ReviewCredits(_Lax):
    """``charged`` is the net checks the review cost the account (wire key
    stays ``credits``), its citation checks included. It is final once no
    verification or citation check is running: read it at ``completed``."""

    charged: int = 0


class ReviewResult(_Lax):
    """The one answer to read for a claim: the verification's verdict when it
    completed, else the assessment's. ``source`` says which
    (``assessment`` or ``verification``)."""

    verdict: str = ""
    confidence: str | None = None
    source: str = ""
    is_issue: bool = False


class ReviewAssessment(_Lax):
    """A claim's initial assessment. ``status``: ``pending`` | ``running`` |
    ``completed`` | ``failed``. On ``completed`` the fields mean what they
    mean on an ``/assess`` row, ``verdict`` ``"No Public Record"`` included
    (no score, a ``confidence`` of ``"medium"`` or ``"low"``, and a
    ``result.is_issue`` that is true when it is the claim's final answer); on
    ``failed`` see ``failure`` (``code`` is an open set, as on ``/assess``;
    ``error_code`` and ``hint`` are its 2.x names, deprecated and kept)."""

    status: str = ""
    verdict: str | None = None
    confidence: str | None = None
    rationale: str | None = None
    #: **Deprecated:** always null. Kept so code that reads it keeps working.
    dissent: str | None = None
    #: The pages consulted for the assessment, as title and link,
    #: as on an ``/assess`` row (:attr:`AssessClaim.searched_pages`). ``[]``
    #: when there is nothing to show, and from servers that predate the field.
    searched_pages: list[SearchedPage] = Field(default_factory=list)
    verification_url: str | None = None
    #: **Deprecated**, use ``failure.code`` (``no_checkable_claim`` where this
    #: reads ``no_claim``).
    error_code: str | None = Field(default=None, json_schema_extra={"deprecated": True})
    #: **Deprecated**, use :attr:`more_claims`.
    identified_claims: list[str] = Field(default_factory=list, json_schema_extra={"deprecated": True})
    #: **Deprecated**, use ``failure.hint`` (on a failed assessment).
    hint: str | None = Field(default=None, json_schema_extra={"deprecated": True})
    #: With ``suggest_edits=True``: the claim with its wrong part corrected,
    #: from the assessment's reasoning, when it found the claim "False" or
    #: "Mostly False" with high confidence. ``None`` otherwise, and from
    #: servers that predate the field. Not itself verified: review it, or
    #: run it through ``verify``, before using it.
    suggested_rewrite: str | None = None
    failure: FailureBlock | None = None

    @model_validator(mode="before")
    @classmethod
    def _read_newer_shape(cls, data: Any, info: ValidationInfo) -> Any:
        if not _legacy(info):
            return cls._as_sent(data)
        if not _is_newer(data, "more_claims"):
            return data
        failure = data.get("failure") if isinstance(data.get("failure"), dict) else {}
        more = data.get("more_claims") or []
        completed = not failure and data.get("verdict") is not None
        return _fill(
            data,
            identified_claims=more,
            error_code=_old_code(failure.get("code"), "no_claim") if failure else None,
            hint=_REVIEW_COMPOUND_HINT if completed and more else None,
        )

    @property
    def more_claims(self) -> list[str]:
        """Other claims found in the passage that were not checked. Replaces
        ``identified_claims``, which is deprecated and kept."""
        sent = _sent_as(self, "more_claims", _STRS)
        return sent if sent is not None else list(self.identified_claims)


class ReviewVerification(_Lax):
    """A claim's full verification. ``status``: ``processing`` | ``completed`` |
    ``failed``; while ``processing`` only ``status``, ``content_status`` and
    the ids are set. ``content_status`` is ``purged`` once the verification
    was deleted or removed by its account's retention period: the verdict and
    ids stay, the text fields and links are ``None``.

    ``visibility`` and ``depth`` are what the verification actually has: a
    verdict served from an earlier check keeps its own visibility and may be
    ``standard`` for a ``low`` request. Sources are on the verification
    itself: ``client.verifications.get(verification_id)``, or ``url``.
    """

    status: str = ""
    content_status: str = "available"
    verification_id: str | None = None
    task_id: str | None = None
    claim: str | None = None
    language: str | None = None
    visibility: str | None = None
    depth: str | None = None
    #: A :data:`VerificationVerdict` once completed (``"No Public Record"``
    #: included, with ``lenz_score`` ``None``).
    verdict: str | None = None
    confidence: str | None = None
    lenz_score: int | float | None = None
    key_finding: str | None = None
    executive_summary: str | None = None
    suggested_rewrite: str | None = None
    warnings: list[str] = Field(default_factory=list)
    created_at: str | None = None
    #: **Deprecated**, use :attr:`completed_at`. Set only when the check
    #: completed on a later UTC day than ``created_at``.
    modified_at: str | None = Field(default=None, json_schema_extra={"deprecated": True})
    verification_url: str | None = None
    url: str | None = None
    failure: FailureBlock | None = None
    trace: VerificationTrace | None = None

    @model_validator(mode="before")
    @classmethod
    def _read_newer_shape(cls, data: Any, info: ValidationInfo) -> Any:
        if not _legacy(info):
            return cls._as_sent(data)
        return _deep_check_failure(_fill_modified_at(data))

    @property
    def completed_at(self) -> str | None:
        """When the verification completed. From the original response shape it
        is known only through ``modified_at``: set when that is, ``None`` on a
        same-day completion."""
        sent = _sent_as(self, "completed_at", _STR)
        return sent if sent is not None else self.modified_at


class SuggestedEdit(_Lax):
    """One replacement in the draft: the span ``start``..``end`` of the
    ``text`` you sent (Unicode code points, ``end`` exclusive, as in
    ``Position``), ``text`` exactly that slice, and ``replacement`` what takes
    its place (``""`` deletes it). ``position`` is the index of the claim
    row's ``positions`` entry the edit sits in, for grouping by passage.

    Compare ``text`` with your draft before you apply an edit, so a draft that
    changed since is never edited in the wrong place."""

    position: int = 0
    start: int = 0
    end: int = 0
    text: str = ""
    replacement: str = ""


class SuggestedEdits(_Lax):
    """The smallest edits to the draft that make it say what the claim's
    ``suggested_rewrite`` says (the verification's, or the assessment's on a
    claim that stayed on its initial verdict), in the draft's own language
    (``review(..., suggest_edits=True)``).

    ``status`` is ``"pending"`` while they are computed (``edits`` is
    ``None``; keep polling) and ``"completed"`` once settled, which includes
    settling on none (``edits == []``: no edit could be made safely, or it
    could not be computed). They are not themselves verified:
    review them before you publish."""

    status: str = ""
    edits: list[SuggestedEdit] | None = None


class ReviewClaim(_Lax):
    """One claim of the draft, in the order the draft's claims were read.

    ``result`` is ``None`` until the assessment completes, and on a failed
    one. ``escalation`` is ``None`` until then too. ``verification`` is set
    once full verification was planned for the claim.

    ``positions`` lists every place the draft makes the claim, in text
    order, at most 10 (see ``Position``). ``start`` / ``end`` index the
    ``text`` you sent in Unicode code points (``text[start:end]`` in Python;
    ``end`` exclusive), the same coordinates as a citation's ``position``.
    For a URL draft, ``start`` and ``end`` are ``None`` and ``text`` carries
    the passage. ``positions`` is ``None`` when the claims could not be
    located, or once a zero-retention draft is gone (and from servers that
    predate the field).
    """

    index: int = 0
    claim: str | None = None
    positions: list[Position] | None = None
    result: ReviewResult | None = None
    assessment: ReviewAssessment = Field(default_factory=ReviewAssessment)
    escalation: Escalation | None = None
    verification: ReviewVerification | None = None
    #: The claim's suggested edits to the draft (``review(...,
    #: suggest_edits=True)``). ``None`` when not asked, when the claim got no
    #: suggested rewrite from a completed verification or its assessment, when its passage is not in a
    #: supported language or could not be placed, once a zero-retention draft
    #: is gone, and from servers that predate the field.
    suggested_edits: SuggestedEdits | None = None


class ReviewIssue(_Lax):
    """A claim whose final verdict is ``False``, ``Mostly False`` or ``Mixed``,
    or whose verification or assessment found ``No Public Record`` (``verdict`` reads that
    label, ``lenz_score`` is absent and there is no suggested edit; the review
    reads ``issues_found``, not ``incomplete``).

    ``source`` says which check the verdict comes from: ``verification`` (full
    verification, with ``verification_id``, ``url`` and ``key_finding``) or
    ``assessment`` (the initial assessment only; ``escalation`` says why it was not
    escalated, and ``rationale`` is the reviewers' note).
    ``verified_claim`` is the verification's wording of the claim when it
    differs from ``claim``. ``failure`` is set when the claim's verification
    failed.
    """

    claim_index: int = 0
    claim: str | None = None
    verified_claim: str | None = None
    verdict: str = ""
    confidence: str | None = None
    source: str = ""
    verification_id: str | None = None
    verification_status: str | None = None
    verification_url: str | None = None
    url: str | None = None
    escalation: Escalation | None = None
    key_finding: str | None = None
    rationale: str | None = None
    #: The claim rewritten so the findings support it: the verification's when
    #: the claim has one, otherwise, when the review asked for suggested
    #: edits, the assessment's (for a claim found "False" or "Mostly False"
    #: with high confidence); ``source`` says which check it came from.
    #: ``None`` when neither suggested one. It is a suggestion and has not
    #: been verified itself: review it, or run it through ``verify``, before
    #: you use it.
    suggested_rewrite: str | None = None
    failure: FailureBlock | None = None
    #: A copy of its claim row's ``suggested_edits``.
    suggested_edits: SuggestedEdits | None = None

    @model_validator(mode="before")
    @classmethod
    def _read_newer_shape(cls, data: Any, info: ValidationInfo) -> Any:
        if not _legacy(info):
            return cls._as_sent(data)
        # An issue's failure is its verification's.
        return _deep_check_failure(data)


class ReviewFailure(_Lax):
    """A claim outside the issues whose work failed. ``stage`` is
    ``assessment`` or ``verification``."""

    claim_index: int = 0
    claim: str | None = None
    stage: str = ""
    failure: FailureBlock | None = None

    @model_validator(mode="before")
    @classmethod
    def _read_newer_shape(cls, data: Any, info: ValidationInfo) -> Any:
        if not _legacy(info):
            return cls._as_sent(data)
        if isinstance(data, dict) and data.get("stage") == "verification":
            return _deep_check_failure(data)
        return data


class ReviewCitationResult(_Lax):
    """The one answer to read for a citation, derived from its ``check``.

    ``finding``, most serious first: ``doi_not_found``, ``page_not_found``,
    ``contradicted``, ``quote_not_in_source``, ``not_in_source``,
    ``partly_supported``, ``metadata_mismatch`` (each an issue), then
    ``supported`` and ``unchecked``. ``source`` says which check the finding
    came from: ``doi``, ``page``, ``support``, ``quote`` or ``metadata``;
    ``None`` on ``unchecked``.
    """

    finding: str = ""
    source: str | None = None
    is_issue: bool = False


class ReviewCitationRecord(_Lax):
    """The registry's record of the cited work: of the DOI the draft writes,
    or of the work found for a reference that has no URL or DOI."""

    title: str | None = None
    authors: list[str] = Field(default_factory=list)
    year: int | None = None
    journal: str | None = None


class ReviewCitationDifference(_Lax):
    """One way the reference differs from the registry's record. ``field``
    is ``title``, ``authors``, ``year`` or ``journal``."""

    field: str = ""
    cited: str | None = None
    registered: str | None = None


class ReviewCitationCheck(_Lax):
    """A citation's check. ``status`` is progress, as on ``assessment``:
    ``pending`` | ``running`` | ``completed`` | ``failed``.

    - ``page_read``: ``full``, ``partial``, ``not_found`` or ``none``.
    - ``source_url``: where the text was actually read from (after
      redirects, or a free copy of a paper). ``source_version``, for a DOI:
      ``published``, ``accepted`` or ``submitted``.
    - ``support``: ``supported``, ``partly_supported``, ``contradicted``,
      ``not_in_source`` or ``unchecked``. ``snippet`` is the verified passage
      of the source it rests on; ``rationale`` is a reviewer's note, not a
      checked source.
    - ``quote``: ``matched``, ``not_in_source`` or ``unchecked``; ``None``
      when the draft quoted nothing from this source. ``missing_quote`` is
      the quoted excerpt the quote check did not find; ``None`` unless
      ``quote`` is ``not_in_source``.
    - ``doi_registered``, ``metadata`` (``consistent``, ``mismatch`` or
      ``unchecked``), ``metadata_differences`` and ``registered``: set for a
      DOI, and for a reference with no URL or DOI that was found in the
      registry by its authors, year and title (the row's ``doi`` stays
      ``None``; ``source_url`` links the record). ``metadata`` alone is also
      set for a reference no sentence cites that was compared with the page
      at its own address: ``consistent`` when the page has the title the
      reference gives, ``mismatch`` when the page is another work. That
      mismatch has no ``metadata_differences`` and no ``registered``;
      ``page_title`` is the title of the page.
    - ``unchecked_reason`` and ``hint``: why the finding is ``unchecked`` and
      what to do next. The reasons are an open set, e.g. ``no_text``,
      ``partial_text``, ``login_required``, ``blocked``, ``unsupported_site``,
      ``no_statement``, ``invalid_url``, ``other_version``, ``inconclusive``,
      ``ambiguous_reference``.
    - ``failure``: on a ``failed`` check.
    """

    status: str = ""
    page_read: str | None = None
    page_title: str | None = None
    page_published_date: str | None = None
    page_language: str | None = None
    source_url: str | None = None
    source_version: str | None = None
    support: str | None = None
    snippet: str | None = None
    rationale: str | None = None
    quote: str | None = None
    missing_quote: str | None = None
    doi_registered: bool | None = None
    metadata: str | None = None
    metadata_differences: list[ReviewCitationDifference] = Field(default_factory=list)
    registered: ReviewCitationRecord | None = None
    unchecked_reason: str | None = None
    hint: str | None = None
    failure: FailureBlock | None = None


class ReviewCitation(_Lax):
    """One citation of the draft (a URL, a DOI or a reference where the draft
    uses it), in the draft's order. Only on a review that asked for the
    citation check. ``cited_url`` and ``doi`` are both ``None`` for a
    reference that has neither.

    ``reference`` is the citation as the draft writes it; ``statement`` the
    draft's sentence it is attached to, with link syntax reduced to its
    words; ``quotes`` the words the draft quotes from this source.
    ``position`` locates ``statement`` in the text as sent (its ``text`` is
    ``None``: the row carries the ``statement``). ``result`` is
    ``None`` until the check has ended, and on a failed row with nothing
    established.
    """

    index: int = 0
    reference: str | None = None
    cited_url: str | None = None
    doi: str | None = None
    statement: str | None = None
    quotes: list[str] = Field(default_factory=list)
    position: Position | None = None
    result: ReviewCitationResult | None = None
    check: ReviewCitationCheck = Field(default_factory=ReviewCitationCheck)


class ReviewCitationIssue(_Lax):
    """A citation whose finding is an issue (see ``ReviewCitationResult``);
    most serious first, then in the draft's order.

    ``snippet`` and ``rationale`` are set only when ``source`` is
    ``support``. On ``quote_not_in_source``, ``missing_quote`` is the quoted
    excerpt that was not found. On ``metadata_mismatch``,
    ``metadata_differences`` says what differs from the registry's record;
    when it is empty, the reference was compared with the page at its own
    address, and ``page_title`` is the title of that page. ``failure`` is set
    when another part of the check failed after the finding was established.
    """

    citation_index: int = 0
    reference: str | None = None
    cited_url: str | None = None
    doi: str | None = None
    statement: str | None = None
    quotes: list[str] = Field(default_factory=list)
    position: Position | None = None
    finding: str = ""
    source: str | None = None
    snippet: str | None = None
    rationale: str | None = None
    missing_quote: str | None = None
    metadata_differences: list[ReviewCitationDifference] = Field(default_factory=list)
    page_title: str | None = None
    failure: FailureBlock | None = None


class ReviewMoreCitation(_Lax):
    """A citation found in the draft past the ones this review checked:
    found but not checked. Send it in a later request to check it.
    ``sentence`` is the draft's sentence around it. ``cited_url`` and ``doi``
    are both ``None`` for a reference that has neither, which cannot be sent
    as a pair by its address."""

    index: int = 0
    reference: str | None = None
    cited_url: str | None = None
    doi: str | None = None
    sentence: str | None = None
    position: Position | None = None


class ReviewCitationFailure(_Lax):
    """A citation whose check failed with nothing established."""

    citation_index: int = 0
    reference: str | None = None
    cited_url: str | None = None
    doi: str | None = None
    failure: FailureBlock | None = None


class UncheckedItem(_Lax):
    """An unchecked overflow statement, citation, or figure from ``review.unchecked``.

    ``item_id`` is an opaque identifier (``itm_...``): pass it in ``item_ids``
    to ``continue_review()`` to check this item. ``index`` is **deprecated** in
    favour of ``item_id``.
    """

    item_id: str | None = None
    verifier: str = "fact"
    index: int | None = Field(default=None, json_schema_extra={"deprecated": True})
    statement: str = ""
    citation: str | None = None
    positions: list[Position] = Field(default_factory=list)


# ── Unified findings & /check ───────────────────────────────────────────

VerifierKind: TypeAlias = Literal["fact", "citation", "math", "visual", "logic", "reference"]
FindingStatus: TypeAlias = Literal["completed", "failed"]
AccuracyVerdict: TypeAlias = Literal[
    "Accurate",
    "Mostly accurate",
    "Mixed",
    "Mostly inaccurate",
    "Inaccurate",
    "No Public Record",
]
CitationVerdict: TypeAlias = Literal[
    "Supported",
    "Partly supported",
    "Contradicted",
    "Unsupported",
    "Not checked",
]
FindingVerdict: TypeAlias = AccuracyVerdict | CitationVerdict | str
FindingTriage: TypeAlias = Literal["fix", "review", "ok", "not_checked"]
RunStatus: TypeAlias = Literal["queued", "running", "completed", "failed", "cancelled"]
RunResult: TypeAlias = Literal["clean", "needs_review", "issues_found", "incomplete", "unchecked"]


class ReviewRegistered(ReviewCitationRecord):
    """The registry's record of the cited work on a citation finding."""


class ReviewMetadataDifference(ReviewCitationDifference):
    """One way the reference differs from the registry's record on a citation finding."""


Failure = FailureBlock


class SuggestedEditItem(_Lax):
    """One character-offset edit inside a finding's ``suggestion.edits``."""

    start: int = 0
    end: int = 0
    text: str = ""
    replacement: str = ""


class Suggestion(_Lax):
    """Unified rewrite and character-level edits for a finding."""

    rewrite: str | None = None
    edits: list[SuggestedEditItem] = Field(default_factory=list)


class FactFindingDetail(_Lax):
    """Fact-verifier detail block on a ``Finding``.

    ``sources`` lists the key sources returned with the finding;
    ``sources_researched`` counts every candidate source examined during
    research for this statement (``None`` when not reported, including on
    servers that predate it); ``url`` links the full report when one was
    generated. ``coverage`` is the warranty block for a completed fact
    finding, sent only to the account that owns the review or check (on
    ``POST /check``, ``GET /checks/{id}``, ``GET /reviews/{id}`` and the
    ``review.completed`` webhook). It is ``None`` for anyone else, for a failed
    finding, and on servers that predate it. See :class:`Coverage`.
    """

    sources: list[TraceSource] = Field(default_factory=list)
    sources_researched: int | None = None
    url: str | None = None
    coverage: Coverage | None = None


class CitationCited(_Lax):
    """What the draft cited on a citation finding."""

    reference: str | None = None
    url: str | None = None
    doi: str | None = None
    quotes: list[str] = Field(default_factory=list)


class CitationSourcePage(_Lax):
    """The source page or record read for a citation finding."""

    url: str | None = None
    title: str | None = None
    published_date: str | None = None
    language: str | None = None
    version: str | None = None
    read: str | None = None


class CitationRegistry(_Lax):
    """Bibliographic registry record and differences for a citation finding."""

    registered: ReviewRegistered | None = None
    differences: list[ReviewMetadataDifference] = Field(default_factory=list)


class CitationFindingDetail(_Lax):
    """Citation-verifier detail block on a ``Finding``."""

    cited: CitationCited = Field(default_factory=CitationCited)
    source: CitationSourcePage = Field(default_factory=CitationSourcePage)
    reason: str | None = None
    snippet: str | None = None
    missing_quote: str | None = None
    registry: CitationRegistry = Field(default_factory=CitationRegistry)
    hint: str | None = None


class MathFindingDetail(_Lax):
    """Math-verifier (``verifier == "math"``) reported vs. computed values."""

    reported: str | None = None
    computed: str | None = None
    difference: str | None = None
    kind: str | None = None


class VisualFindingDetail(_Lax):
    """Visual-verifier (``verifier == "visual"``) exhibit vs. prose details."""

    figure_label: str | None = None
    figure_value: str | None = None
    prose_claim: str | None = None


class Finding(_Lax):
    """Unified finding returned in ``review.findings`` and ``check.findings``.

    ``index`` is the 0-based position in the returned ``findings`` list.
    ``item_id`` is an opaque identifier (``itm_...``) for the finding within its
    parent review: pass it in ``item_ids`` to ``continue_review()`` to retry a
    failed finding that was not charged.

    ``review_index`` is **deprecated** in favour of ``item_id``. It is the
    0-based index within the parent review for this verifier — statement index
    for ``fact``, ``math``, and ``logic``, and citation/figure/reference
    occurrence index for ``citation``, ``visual``, and ``reference`` — or the
    0-based input item index on standalone ``/check`` (``None`` when omitted by
    older servers). It is still accepted in the deprecated
    ``check(review_id=..., items=[...])`` for ``fact``, ``citation``, ``math``,
    and ``logic`` findings that came from that review (not standalone ``/check``
    findings).
    """

    index: int = 0
    item_id: str | None = None
    #: **Deprecated** in favour of :attr:`item_id`.
    review_index: int | None = Field(default=None, json_schema_extra={"deprecated": True})
    verifier: str = "fact"
    status: str = "completed"
    #: Server-classified action bucket: ``"fix"``, ``"review"``, ``"ok"``, or ``"not_checked"``.
    triage: str | None = None
    #: **Deprecated** in favor of :attr:`triage` (or :attr:`flagged`).
    is_issue: bool = False
    statement: str | None = None
    positions: list[Position] | None = None
    verdict: str | None = None
    confidence: str | None = None
    rationale: str | None = None
    suggestion: Suggestion | None = None
    fact: FactFindingDetail | None = None
    citation: CitationFindingDetail | None = None
    math: MathFindingDetail | None = None
    visual: VisualFindingDetail | None = None
    failure: Failure | None = None

    @property
    def flagged(self) -> bool:
        """``True`` when this finding needs attention (``triage`` in ``("fix", "review")``).

        Falls back to :attr:`is_issue` on payloads from older servers that omit ``triage``.
        """
        if self.triage is not None:
            return self.triage in ("fix", "review")
        return bool(self.is_issue)


ReviewFinding = Finding


class RunProgress(_Lax):
    """Live progress snapshot on an in-flight ``Review`` or ``Check``.

    ``message`` is a short human-readable status line, ``completed`` is the
    number of finished items so far, and ``total`` is the planned item count
    when known (``None`` before planning finishes). ``None`` on settled runs
    and on responses from older servers.
    """

    _null_str = field_validator("message", mode="before")(_none_to_str)
    _null_int = field_validator("completed", mode="before")(_none_to_int)

    message: str = ""
    completed: int = 0
    total: int | None = None


class TriageCounts(_Lax):
    """Counts of findings per server triage bucket on :class:`Stats`."""

    _null_int = field_validator("fix", "review", "ok", "not_checked", mode="before")(_none_to_int)

    fix: int = 0
    review: int = 0
    ok: int = 0
    not_checked: int = 0


class Stats(_Lax):
    """Unified run counts on ``ReviewFull``, ``ReviewIssues``, ``ReviewListItem``,
    and ``Check``.

    ``triage`` breaks down findings by server action bucket (``fix``, ``review``,
    ``ok``, ``not_checked``), and ``completed`` counts finished checks.
    ``checked`` and ``issues`` are deprecated in favor of ``completed`` and
    ``triage``.

    ``sources`` and ``domains`` count the web sources and distinct domains
    consulted across the run; either may be ``None`` when unavailable or
    omitted (for example under zero-retention policies).
    """

    _null_int = field_validator("completed", "checked", "issues", "failed", "unchecked", mode="before")(_none_to_int)

    @model_validator(mode="before")
    @classmethod
    def _fill_completed(cls, data: Any) -> Any:
        if isinstance(data, dict) and "completed" not in data and "checked" in data:
            return {**data, "completed": data["checked"]}
        return data

    triage: TriageCounts | None = None
    completed: int = 0
    #: **Deprecated** in favor of :attr:`completed`.
    checked: int = 0
    #: **Deprecated** in favor of :attr:`triage`.
    issues: int = 0
    failed: int = 0
    unchecked: int = 0
    sources: int | None = None
    domains: int | None = None


class RunWarning(_Lax):
    """Non-fatal run warning on ``ReviewFull``, ``ReviewIssues``, or ``Check``.

    ``code`` is a machine-readable warning identifier (open string),
    ``verifier`` names the verifier it applies to when scoped (or ``None`` for
    run-wide warnings), and ``message`` is a human-readable explanation.
    """

    _null_str = field_validator("code", "message", mode="before")(_none_to_str)

    code: str = ""
    verifier: str | None = None
    message: str = ""


class Check(Result):
    """Unified response for ``POST /check``, ``GET /checks/{check_id}``, and
    ``POST /checks/{check_id}/cancel``."""

    _null_warnings = field_validator("warnings", mode="before")(_none_to_list)

    @model_validator(mode="before")
    @classmethod
    def _fill_result(cls, data: Any) -> Any:
        if isinstance(data, dict) and "result" not in data and "outcome" in data:
            return {**data, "result": data["outcome"]}
        return data

    check_id: str = ""
    verifier: str = "fact"
    #: Run lifecycle status: ``"queued"``, ``"running"``, ``"completed"``,
    #: ``"failed"``, or ``"cancelled"``.
    status: str = "queued"
    #: Five-value run result once terminal: ``"clean"``, ``"needs_review"``,
    #: ``"issues_found"``, ``"incomplete"``, or ``"unchecked"``.
    result: str | None = None
    #: **Deprecated** in favor of :attr:`result`.
    outcome: str | None = None
    created_at: str = ""
    completed_at: str | None = None
    language: str = "en"
    poll_after_seconds: int | None = None
    progress: RunProgress | None = None
    stats: Stats | None = None
    credits: ReviewCredits = Field(default_factory=ReviewCredits)
    findings: list[Finding] = Field(default_factory=list)
    warnings: list[RunWarning] = Field(default_factory=list)
    failure: Failure | None = None

    #: Whether a 409 ``idempotency_conflict`` naming the check settled the call.
    _settled_by_conflict: bool = PrivateAttr(default=False)

    @property
    def settled_by_conflict(self) -> bool:
        """``True`` when this response is a 409 ``idempotency_conflict`` that
        named the check; ``False`` otherwise."""
        return self._settled_by_conflict


CheckResult = Check


class CheckSummary(_Lax):
    """Summary of one check returned by ``GET /checks``."""

    _null_str = field_validator("check_id", "verifier", "status", "created_at", "language", mode="before")(_none_to_str)
    _null_purged = field_validator("purged", mode="before")(_none_to_bool)

    @field_validator("credits", mode="before")
    @classmethod
    def _null_credits(cls, value: Any) -> Any:
        return ReviewCredits() if value is None else value

    @model_validator(mode="before")
    @classmethod
    def _fill_result(cls, data: Any) -> Any:
        if isinstance(data, dict) and "result" not in data and "outcome" in data:
            return {**data, "result": data["outcome"]}
        return data

    check_id: str = ""
    verifier: str = "fact"
    status: str = ""
    result: str | None = None
    review_id: str | None = None
    created_at: str = ""
    completed_at: str | None = None
    language: str = "en"
    stats: Stats | None = None
    credits: ReviewCredits = Field(default_factory=ReviewCredits)
    failure: Failure | None = None
    purged: bool = False


class CheckListPage(Result):
    """One page of checks from ``GET /checks``."""

    items: list[CheckSummary] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 20


# ── /citecheck ──────────────────────────────────────────────────────────
#
# ``POST /citecheck`` checks the citations of a draft, or statement-source
# pairs sent as they are, without the rest of a review. The rows, issues and
# failures are the review's own models.


class CitecheckStarted(Result):
    """Returned by ``POST /citecheck`` (HTTP 202). ``status`` is always
    ``"queued"``: the receipt, not the current state."""

    citecheck_id: str = ""
    status: str = "queued"

    #: Whether a 409 ``idempotency_conflict`` naming the check settled the call.
    _settled_by_conflict: bool = PrivateAttr(default=False)

    @property
    def settled_by_conflict(self) -> bool:
        """``True`` when this receipt is a 409 ``idempotency_conflict`` that
        named the check (a resend with the same key landed while the first
        submit's check was being created: this call started it, and
        ``http_status`` is 409); ``False`` on the usual 202 receipt. Not part
        of ``model_dump()``. Since 3.2."""
        return self._settled_by_conflict


class CitecheckPolicy(_Lax):
    """``max_citations``: how many citations are checked (for pairs, the
    number of pairs: every pair is checked)."""

    max_citations: int | None = None


class CitecheckSummary(_Lax):
    """Counts over the check, as on a review's ``summary``. ``citations_found``
    is the citations in the text, or the pairs sent; ``None`` until read."""

    citations_found: int | None = None
    citations_selected: int | None = None
    citation_limit: int | None = None
    #: **Deprecated**, use :attr:`citation_limit_exceeded`.
    citation_limit_reached: bool | None = Field(default=None, json_schema_extra={"deprecated": True})
    citation_checks: ReviewCitationCheckCounts | None = None
    citation_issues: int = 0

    @model_validator(mode="before")
    @classmethod
    def _read_newer_shape(cls, data: Any, info: ValidationInfo) -> Any:
        if not _legacy(info):
            return cls._as_sent(data)
        if _is_newer(data, "citation_limit_exceeded"):
            return _fill(data, citation_limit_reached=data["citation_limit_exceeded"])
        return data

    @property
    def citation_limit_exceeded(self) -> bool | None:
        """``citations_found`` is over ``citation_limit``: some were left out."""
        sent = _sent_as(self, "citation_limit_exceeded", _BOOL)
        return sent if sent is not None else self.citation_limit_reached


class Citecheck(Result):
    """``GET /citechecks/{citecheck_id}``: a citation check as it stands.

    ``status``: ``queued`` → ``running`` → ``completed``, or ``failed``, or
    ``cancelled`` (stopped elsewhere; ``citecheck_and_wait`` raises the failed
    error for it, ``failure_class`` ``cancelled``).
    ``outcome`` is ``None`` until it ends, then ``clean``, ``issues_found``,
    ``incomplete`` (a citation could not be checked for a reason of ours) or
    ``unchecked``. ``citations``, ``citation_issues`` and ``citation_failures``
    are the review's rows. ``more_citations`` lists the citations of the text
    past the ones checked; ``None`` until the text is read, ``[]`` for pairs.
    """

    citecheck_id: str = ""
    status: str = ""
    #: Five-value run result once terminal.
    result: str | None = None
    #: **Deprecated** in favor of :attr:`result`.
    outcome: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _fill_result(cls, data: Any) -> Any:
        if isinstance(data, dict) and "result" not in data and "outcome" in data:
            return {**data, "result": data["outcome"]}
        return data

    created_at: str = ""
    completed_at: str | None = None
    poll_after_seconds: int | None = None
    policy: CitecheckPolicy = Field(default_factory=CitecheckPolicy)
    summary: CitecheckSummary = Field(default_factory=CitecheckSummary)
    credits: ReviewCredits = Field(default_factory=ReviewCredits)
    citations: list[ReviewCitation] = Field(default_factory=list)
    citation_issues: list[ReviewCitationIssue] = Field(default_factory=list)
    citation_failures: list[ReviewCitationFailure] = Field(default_factory=list)
    more_citations: list[ReviewMoreCitation] | None = None
    failure: FailureBlock | None = None


class _ReviewHeader(_Lax):
    review_id: str = ""
    status: str = ""
    #: Five-value run result once terminal: ``"clean"``, ``"needs_review"``,
    #: ``"issues_found"``, ``"incomplete"``, or ``"unchecked"``.
    result: str | None = None
    #: **Deprecated** in favor of :attr:`result`.
    outcome: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _fill_result(cls, data: Any) -> Any:
        if isinstance(data, dict) and "result" not in data and "outcome" in data:
            return {**data, "result": data["outcome"]}
        return data

    created_at: str = ""
    completed_at: str | None = None
    language: str = "en"
    policy: EscalationPolicy = Field(default_factory=EscalationPolicy)
    #: **Deprecated** in favor of :attr:`stats` (and on full/issues views,
    #: :attr:`ReviewEnvelope.warnings` and :attr:`ReviewEnvelope.unchecked`).
    #: Retained for backward compatibility.
    summary: ReviewSummary = Field(default_factory=ReviewSummary)
    stats: Stats | None = None
    credits: ReviewCredits = Field(default_factory=ReviewCredits)


class ReviewContinuationProgress(_Lax):
    """Item counts for a review continuation.

    ``total`` is the number of items in the run, split into ``completed``,
    ``failed``, and ``remaining`` (still pending or running).
    """

    _null_int = field_validator("total", "completed", "failed", "remaining", mode="before")(_none_to_int)

    total: int = 0
    completed: int = 0
    failed: int = 0
    remaining: int = 0


class ReviewContinuation(_Lax):
    """Status and progress of one continuation of a review.

    ``run_id`` identifies the run: pass it to ``get_review()`` to report this
    run, or to ``cancel_review()`` to stop only this one. ``status`` is its
    lifecycle, separate from the review's own ``status``, and ends as
    ``completed``, ``failed``, or ``cancelled``. ``progress`` carries the item
    counts, ``credits`` the checks billed by this run, and ``failure`` the
    reason when it failed.
    """

    _null_str = field_validator("run_id", "status", mode="before")(_none_to_str)

    @field_validator("progress", mode="before")
    @classmethod
    def _null_progress(cls, value: Any) -> Any:
        return ReviewContinuationProgress() if value is None else value

    @field_validator("credits", mode="before")
    @classmethod
    def _null_credits(cls, value: Any) -> Any:
        return ReviewCredits() if value is None else value

    run_id: str = ""
    status: str = ""
    progress: ReviewContinuationProgress = Field(default_factory=ReviewContinuationProgress)
    credits: ReviewCredits = Field(default_factory=ReviewCredits)
    failure: FailureBlock | None = None


class ReviewContinueAccepted(Result):
    """Returned by ``POST /reviews/{review_id}/continue`` (HTTP 202) when a
    continuation is queued.

    ``continuation`` is the run as accepted, and ``run_id`` is a shortcut for
    ``continuation.run_id``. Wait ``poll_after_seconds``, then read the run with
    ``get_review(review_id, run_id=...)``. ``settled_by_conflict`` is ``True``
    when this receipt comes from a 409 ``idempotency_conflict`` that named the
    continuation.

    When nothing eligible remains, ``continue_review()`` returns ``ReviewFull``
    (HTTP 200) instead.
    """

    _null_str = field_validator("review_id", mode="before")(_none_to_str)

    @field_validator("continuation", mode="before")
    @classmethod
    def _null_continuation(cls, value: Any) -> Any:
        return ReviewContinuation() if value is None else value

    review_id: str = ""
    continuation: ReviewContinuation = Field(default_factory=ReviewContinuation)
    poll_after_seconds: int | None = None

    #: Whether a 409 ``idempotency_conflict`` naming the continuation settled the call.
    _settled_by_conflict: bool = PrivateAttr(default=False)

    @property
    def run_id(self) -> str:
        return self.continuation.run_id

    @property
    def settled_by_conflict(self) -> bool:
        return self._settled_by_conflict


class ReviewEnvelope(_ReviewHeader):
    """What both views of ``GET /reviews/{review_id}`` carry.

    ``status`` is the lifecycle: ``queued`` → ``running`` → ``completed``,
    or ``failed``, or ``cancelled`` (stopped elsewhere;
    ``review_and_wait`` raises the failed error for it, ``failure_class``
    ``cancelled``). ``outcome`` is ``None`` until the review
    ends, then one of ``clean`` (every selected claim checked, no issue),
    ``issues_found``, ``incomplete`` (some work failed) or ``unchecked`` (it
    failed before any claim was checked; ``failure`` says why).

    On a review that asked for the citation check, a citation issue makes
    ``outcome`` ``issues_found`` too (``issues`` may then be empty: the rows
    are in ``citation_issues``), and a failed citation check makes it
    ``incomplete``. ``status`` reads ``running`` while statement checks,
    verifications, or citation checks are in flight.

    ``issues`` and ``failures`` can change until ``completed``.
    ``poll_after_seconds`` is how long to wait before reading again; ``None``
    once the review has ended. ``progress`` carries live status text and counts
    while running; ``stats``, ``warnings``, and ``unchecked`` replace the
    deprecated ``summary`` block.

    ``continuation`` reports the active or most recent continuation, or the one
    selected with ``run_id``; ``None`` when the review has not been continued.
    ``pending_verifiers`` lists the verifiers whose discovery did not finish
    before the review stopped. ``continue_review()`` resumes them.
    """

    _null_warnings = field_validator("warnings", mode="before")(_none_to_list)
    _null_pending_verifiers = field_validator("pending_verifiers", mode="before")(_none_to_list)

    view: str = ""
    poll_after_seconds: int | None = None
    progress: RunProgress | None = None
    continuation: ReviewContinuation | None = None
    pending_verifiers: list[str] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    warnings: list[RunWarning] = Field(default_factory=list)
    issues: list[ReviewIssue] = Field(default_factory=list)
    failures: list[ReviewFailure] = Field(default_factory=list)
    citation_issues: list[ReviewCitationIssue] = Field(default_factory=list)
    citation_failures: list[ReviewCitationFailure] = Field(default_factory=list)
    #: Statements and citations found past the selected budget (``max_checks``),
    #: in document order. ``None`` until the draft is read.
    unchecked: list[UncheckedItem] | None = None
    #: Claims found past ``max_assessments``, in the draft's order: found but
    #: not checked. ``None`` until the draft is read, ``[]`` when there are none.
    more_claims: list[str] | None = None
    #: Where the draft makes each ``more_claims`` claim: one ``ClaimLocation``
    #: (``claim``, ``positions``) per string, same order, the shape
    #: ``extract(locate=True)`` returns. ``None`` until the draft is read.
    more_claim_locations: list[ClaimLocation] | None = None
    #: Citations found past the ones checked (up to 100): found but not
    #: checked. ``None`` until the draft is read, ``[]`` when there are none.
    more_citations: list[ReviewMoreCitation] | None = None
    failure: FailureBlock | None = None

    def __repr_args__(self) -> list[tuple[str | None, Any]]:
        args = list(super().__repr_args__())
        view_item = next((item for item in args if item[0] == "view"), None)
        if view_item is not None:
            args.remove(view_item)
            rid_idx = next((idx for idx, item in enumerate(args) if item[0] == "review_id"), -1)
            args.insert(rid_idx + 1, view_item)
        return args


class ReviewFull(ReviewEnvelope, Result):
    """``GET /reviews/{review_id}``: the envelope plus every claim."""

    view: str = "full"
    claims: list[ReviewClaim] = Field(default_factory=list)
    citations: list[ReviewCitation] = Field(default_factory=list)


class ReviewIssues(ReviewEnvelope, Result):
    """``GET /reviews/{review_id}?view=issues``: the envelope, no ``claims``."""

    view: str = "issues"


class ReviewListItem(_ReviewHeader):
    """Compact item for the reviews list endpoint (``GET /reviews``)."""

    failure: FailureBlock | None = None


class ReviewList(Result):
    """One page of reviews from ``GET /reviews``."""

    items: list[ReviewListItem] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 20


__all__ = [
    "NO_CHECKABLE_CLAIM",
    "AccuracyVerdict",
    "AssessClaim",
    "AssessResponse",
    "AssessStatus",
    "Assessment",
    "Audit",
    "BatchAccepted",
    "BatchItemResult",
    "CandidateClaim",
    "Certificate",
    "CertificateListPage",
    "CertificateStatus",
    "CertificateSummary",
    "Check",
    "CheckItemInput",
    "CheckListPage",
    "CheckResult",
    "CheckSummary",
    "CitationCited",
    "CitationFindingDetail",
    "CitationRegistry",
    "CitationSourcePage",
    "CitationVerdict",
    "Citecheck",
    "CitecheckPolicy",
    "CitecheckStarted",
    "CitecheckSummary",
    "ClaimLocation",
    "DebateSide",
    "Escalation",
    "EscalationPolicy",
    "Evidence",
    "ExtractOut",
    "ExtractResult",
    "ExtractStatus",
    "ExtractedClaim",
    "ExtractedClaims",
    "ExtractedStatement",
    "FactFindingDetail",
    "Failure",
    "FailureBlock",
    "FailureClass",
    "FileInput",
    "Finding",
    "FindingStatus",
    "FindingTriage",
    "FindingVerdict",
    "MathFindingDetail",
    "MoreClaimLocation",
    "Position",
    "Result",
    "ReviewAssessment",
    "ReviewAssessmentCounts",
    "ReviewCitation",
    "ReviewCitationCheck",
    "ReviewCitationCheckCounts",
    "ReviewCitationDifference",
    "ReviewCitationFailure",
    "ReviewCitationIssue",
    "ReviewCitationRecord",
    "ReviewCitationResult",
    "ReviewClaim",
    "ReviewContinuation",
    "ReviewContinuationProgress",
    "ReviewContinueAccepted",
    "ReviewCredits",
    "ReviewEnvelope",
    "ReviewEscalateInput",
    "ReviewExport",
    "ReviewExportFormat",
    "ReviewFailure",
    "ReviewFinding",
    "ReviewFull",
    "ReviewIssue",
    "ReviewIssues",
    "ReviewList",
    "ReviewListItem",
    "ReviewMetadataDifference",
    "ReviewMoreCitation",
    "ReviewRegistered",
    "ReviewResult",
    "ReviewStarted",
    "ReviewSummary",
    "ReviewVerification",
    "ReviewVerificationCounts",
    "RunProgress",
    "RunResult",
    "RunStatus",
    "RunWarning",
    "Source",
    "Stats",
    "SuggestedEdit",
    "SuggestedEditItem",
    "SuggestedEdits",
    "Suggestion",
    "SuppliedSource",
    "TaskAccepted",
    "TaskAcceptedResult",
    "TaskStatus",
    "TraceSource",
    "TriageCounts",
    "UncheckedItem",
    "Usage",
    "UsageCapacity",
    "UsageCredits",
    "UsageExtract",
    "Verification",
    "VerificationList",
    "VerificationListItem",
    "VerificationResult",
    "VerificationTrace",
    "VerifierKind",
    "VisualFindingDetail",
]
