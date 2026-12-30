"""Shared helper functions and types for file uploads and binary document handling."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Sequence
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from ._core import _exclude_sources_body, _supplied_sources_body, _validate_max_checks, _validate_verifiers
from .errors import LenzUsageError
from .models import FileInput as FileInput, SuppliedSource


def _serialize_verifiers(
    verifiers: Sequence[str] | None,
) -> str | None:
    validated = _validate_verifiers(verifiers)
    if validated is None:
        return None
    return json.dumps(validated)


def _serialize_supplied_sources(
    sources: Sequence[SuppliedSource | dict[str, Any]] | None,
) -> str | None:
    if sources is None:
        return None
    raw_list = _supplied_sources_body(sources, param="supplied_sources")
    return json.dumps(raw_list)


def _serialize_exclude_sources(
    exclude_sources: Sequence[str] | None,
) -> str | None:
    if exclude_sources is None:
        return None
    raw_list = _exclude_sources_body(exclude_sources, param="exclude_sources")
    return json.dumps(raw_list)


def _read_upload_file(
    file: FileInput,
    *,
    filename: str | None = None,
    content_type: str | None = None,
    action: str = "review",
) -> tuple[str, bytes, str]:
    """Validate file input and resolve filename, bytes, and content type."""
    file_bytes: bytes
    resolved_filename: str

    if isinstance(file, (str, os.PathLike)):
        p = Path(file)
        if not p.is_file():
            raise LenzUsageError(f"No such file: {file}", code="invalid_argument", param="file")
        try:
            file_bytes = p.read_bytes()
        except OSError as exc:
            raise LenzUsageError(f"Cannot read file {file}: {exc}", code="invalid_argument", param="file") from exc
        resolved_filename = filename if filename is not None else p.name
    elif isinstance(file, bytes):
        file_bytes = file
        if filename is None:
            raise LenzUsageError(
                "filename is required when file is passed as raw bytes or file-like object.",
                code="invalid_argument",
                param="filename",
            )
        resolved_filename = filename
    elif hasattr(file, "read"):
        try:
            content = file.read()
            if isinstance(content, str):
                file_bytes = content.encode("utf-8")
            else:
                file_bytes = bytes(content)
        except Exception as exc:
            raise LenzUsageError(f"Cannot read file-like object: {exc}", code="invalid_argument", param="file") from exc
        if filename is None:
            name_attr = getattr(file, "name", None)
            if isinstance(name_attr, str) and name_attr:
                resolved_filename = Path(name_attr).name
            else:
                raise LenzUsageError(
                    "filename is required when file is passed as raw bytes or file-like object.",
                    code="invalid_argument",
                    param="filename",
                )
        else:
            resolved_filename = filename
    else:
        raise LenzUsageError(
            f"file must be a path, bytes, or binary stream (got {type(file).__name__}).",
            code="invalid_argument",
            param="file",
        )

    lower_fn = resolved_filename.lower()
    if lower_fn.endswith(".docx"):
        resolved_content_type = (
            content_type or "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        )
    elif lower_fn.endswith(".pdf"):
        resolved_content_type = content_type or "application/pdf"
    elif lower_fn.endswith(".png"):
        resolved_content_type = content_type or "image/png"
    elif lower_fn.endswith(".jpg") or lower_fn.endswith(".jpeg"):
        resolved_content_type = content_type or "image/jpeg"
    elif lower_fn.endswith(".webp"):
        resolved_content_type = content_type or "image/webp"
    elif lower_fn.endswith(".mp3"):
        resolved_content_type = content_type or "audio/mpeg"
    elif lower_fn.endswith(".m4a"):
        resolved_content_type = content_type or "audio/mp4"
    elif lower_fn.endswith(".wav"):
        resolved_content_type = content_type or "audio/wav"
    elif lower_fn.endswith(".ogg"):
        resolved_content_type = content_type or "audio/ogg"
    elif lower_fn.endswith(".webm"):
        resolved_content_type = content_type or "audio/webm"
    else:
        raise LenzUsageError(
            f"Unsupported file format for {action}: {resolved_filename}. Only Word (.docx), PDF (.pdf), "
            "image (.png, .jpg, .webp), and audio (.mp3, .m4a, .wav, .ogg, .webm) files are supported.",
            code="invalid_argument",
            param="file",
        )

    return resolved_filename, file_bytes, resolved_content_type


def _validate_page_range_numbers(
    start_page: int | None,
    end_page: int | None,
) -> None:
    if start_page is not None and (
        isinstance(start_page, bool) or not isinstance(start_page, int) or start_page < 1 or start_page > 300
    ):
        raise LenzUsageError(
            "start_page must be an integer between 1 and 300.",
            code="invalid_argument",
            param="start_page",
        )
    if end_page is not None and (
        isinstance(end_page, bool) or not isinstance(end_page, int) or end_page < 1 or end_page > 300
    ):
        raise LenzUsageError(
            "end_page must be an integer between 1 and 300.",
            code="invalid_argument",
            param="end_page",
        )
    if start_page is not None and end_page is not None and start_page > end_page:
        raise LenzUsageError(
            "start_page must be less than or equal to end_page.",
            code="invalid_argument",
            param="start_page",
        )


def _validate_page_range_pdf(
    start_page: int | None,
    end_page: int | None,
    *,
    filename: str,
    content_type: str,
) -> None:
    is_pdf = content_type == "application/pdf" or filename.lower().endswith(".pdf")
    if (start_page is not None or end_page is not None) and not is_pdf:
        raise LenzUsageError(
            "start_page and end_page are only supported for PDF (.pdf) files.",
            code="invalid_argument",
            param="start_page" if start_page is not None else "end_page",
        )


def _prepare_extract_file_multipart(
    file: FileInput,
    *,
    filename: str | None = None,
    content_type: str | None = None,
    language: str = "",
    focus: str = "",
    locate: bool | None = None,
    start_page: int | None = None,
    end_page: int | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    _validate_page_range_numbers(start_page, end_page)
    resolved_filename, file_bytes, resolved_content_type = _read_upload_file(
        file, filename=filename, content_type=content_type, action="extraction"
    )
    if len(file_bytes) == 0:
        raise LenzUsageError("file payload is empty (0 bytes).", code="invalid_argument", param="file")
    _validate_page_range_pdf(start_page, end_page, filename=resolved_filename, content_type=resolved_content_type)
    files = {"file": (resolved_filename, file_bytes, resolved_content_type)}
    data: dict[str, str] = {}
    if language:
        data["language"] = language
    if focus:
        data["focus"] = focus
    if locate is not None:
        data["locate"] = "true" if locate else "false"
    if start_page is not None:
        data["start_page"] = str(start_page)
    if end_page is not None:
        data["end_page"] = str(end_page)
    return files, data


def _prepare_review_file_multipart(
    file: FileInput,
    *,
    filename: str | None = None,
    content_type: str | None = None,
    max_checks: int | None = None,
    verifiers: Sequence[str] | None = None,
    suggest_edits: bool | None = None,
    language: str = "",
    webhook_url: str | None = None,
    visibility: str = "private",
    supplied_sources: Sequence[SuppliedSource | dict[str, Any]] | None = None,
    exclude_sources: Sequence[str] | None = None,
    start_page: int | None = None,
    end_page: int | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    validated_max_checks = _validate_max_checks(max_checks)
    verifiers_json = _serialize_verifiers(verifiers)
    _validate_page_range_numbers(start_page, end_page)
    exclude_sources_json = _serialize_exclude_sources(exclude_sources)
    resolved_filename, file_bytes, resolved_content_type = _read_upload_file(
        file, filename=filename, content_type=content_type, action="review"
    )
    _validate_page_range_pdf(start_page, end_page, filename=resolved_filename, content_type=resolved_content_type)
    files = {"file": (resolved_filename, file_bytes, resolved_content_type)}

    data: dict[str, str] = {}
    if validated_max_checks is not None:
        data["max_checks"] = str(validated_max_checks)
    if verifiers_json is not None:
        data["verifiers"] = verifiers_json
    if suggest_edits is not None:
        data["suggest_edits"] = "true" if suggest_edits else "false"
    if language:
        data["language"] = language
    if webhook_url is not None:
        data["webhook_url"] = webhook_url
    if visibility:
        data["visibility"] = visibility
    if start_page is not None:
        data["start_page"] = str(start_page)
    if end_page is not None:
        data["end_page"] = str(end_page)

    sources_json = _serialize_supplied_sources(supplied_sources)
    if sources_json is not None:
        data["supplied_sources"] = sources_json
    if exclude_sources_json is not None:
        data["exclude_sources"] = exclude_sources_json

    return files, data


def _sanitize_filename(name: str | None, default_filename: str) -> str:
    if not name or "\x00" in name:
        return default_filename
    cleaned = re.sub(r"[/\\]+", "/", name).strip()
    base = Path(cleaned).name.strip()
    if not base or base in (".", ".."):
        return default_filename
    return base


def _parse_content_disposition_filename(header_value: str | None, default_filename: str) -> str:
    if not header_value:
        return default_filename

    match_rfc = re.search(r"filename\*\s*=\s*([^;]+)", header_value, re.IGNORECASE)
    if match_rfc:
        val = match_rfc.group(1).strip().strip("\"'")
        parts = val.split("'", 2)
        if len(parts) == 3:
            encoding, _, encoded_text = parts
            try:
                raw_fn = unquote(encoded_text, encoding=encoding or "utf-8")
                return _sanitize_filename(raw_fn, default_filename)
            except Exception:
                pass
        else:
            try:
                raw_fn = unquote(val)
                return _sanitize_filename(raw_fn, default_filename)
            except Exception:
                pass

    match_fn = re.search(r'filename\s*=\s*(?:"([^"]+)"|([^;\s]+))', header_value, re.IGNORECASE)
    if match_fn:
        raw_fn = match_fn.group(1) or match_fn.group(2)
        return _sanitize_filename(raw_fn, default_filename)

    msg = EmailMessage()
    msg["content-disposition"] = header_value
    fn = msg.get_filename()
    if fn:
        return _sanitize_filename(fn, default_filename)

    return default_filename
