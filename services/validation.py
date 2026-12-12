"""Input validation helpers for URLs, uploaded spreadsheets, and dataframes."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pandas as pd

from config.constants import (
    GOOGLE_FORM_PATTERNS,
    GOOGLE_SHEET_PATTERN,
    SUPPORTED_SPREADSHEET_EXTENSIONS,
)


@dataclass
class ValidationResult:
    """Structured outcome returned by all validation functions."""

    is_valid: bool
    message: str
    normalized_value: str | None = None
    warnings: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)


def validate_automation_name(name: str) -> ValidationResult:
    """Validate an automation job display name."""
    cleaned = (name or "").strip()
    if not cleaned:
        return ValidationResult(
            is_valid=False,
            message="Automation name cannot be empty.",
        )
    if len(cleaned) < 3:
        return ValidationResult(
            is_valid=False,
            message="Automation name must be at least 3 characters long.",
        )
    if len(cleaned) > 120:
        return ValidationResult(
            is_valid=False,
            message="Automation name must be 120 characters or fewer.",
        )
    return ValidationResult(
        is_valid=True,
        message="Valid automation name.",
        normalized_value=cleaned,
    )


def validate_google_form_url(url: str) -> ValidationResult:
    """Validate and normalize a Google Form URL."""
    raw = (url or "").strip()
    if not raw:
        return ValidationResult(
            is_valid=False,
            message="Please enter a Google Form URL.",
        )

    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ValidationResult(
            is_valid=False,
            message="URL must begin with http:// or https:// and include a valid domain.",
        )

    for idx, pattern in enumerate(GOOGLE_FORM_PATTERNS):
        match = re.match(pattern, raw)
        if match:
            form_id = match.group("form_id")
            is_short = idx == 2
            warnings: list[str] = []
            normalized = raw

            if "/edit" in parsed.path:
                warnings.append(
                    "This appears to be a form editor URL (/edit). "
                    "A public responder URL (/viewform) is recommended for automated filling."
                )
            elif not is_short and "/viewform" not in parsed.path:
                base_prefix = "/forms/d/e/" if "/forms/d/e/" in parsed.path else "/forms/d/"
                normalized = f"https://docs.google.com{base_prefix}{form_id}/viewform"

            return ValidationResult(
                is_valid=True,
                message="Valid Google Form URL detected.",
                normalized_value=normalized,
                warnings=warnings,
                details={
                    "form_id": form_id,
                    "is_short_url": is_short,
                    "host": parsed.netloc.lower(),
                },
            )

    return ValidationResult(
        is_valid=False,
        message=(
            "Invalid Google Form URL. Expected formats: "
            "https://docs.google.com/forms/d/e/.../viewform or https://forms.gle/..."
        ),
    )


def validate_google_sheet_url(url: str) -> ValidationResult:
    """Validate a Google Sheets URL and extract `spreadsheet_id` and optional `gid`."""
    raw = (url or "").strip()
    if not raw:
        return ValidationResult(
            is_valid=False,
            message="Please enter a Google Sheets URL.",
        )

    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ValidationResult(
            is_valid=False,
            message="URL must begin with http:// or https:// and include a valid domain.",
        )

    match = re.match(GOOGLE_SHEET_PATTERN, raw)
    if not match:
        return ValidationResult(
            is_valid=False,
            message=(
                "Invalid Google Sheets URL. Expected format: "
                "https://docs.google.com/spreadsheets/d/<spreadsheet_id>/edit"
            ),
        )

    spreadsheet_id = match.group("spreadsheet_id")
    gid = _extract_gid(parsed.query, parsed.fragment)

    normalized = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"
    if gid:
        normalized = f"{normalized}#gid={gid}"

    return ValidationResult(
        is_valid=True,
        message="Valid Google Sheets URL detected.",
        normalized_value=normalized,
        details={
            "spreadsheet_id": spreadsheet_id,
            "gid": gid or "0",
            "explicit_gid": gid,
        },
    )


def _extract_gid(query: str, fragment: str) -> str | None:
    """Extract numeric sheet `gid` from URL query parameters or fragment."""
    query_params = parse_qs(query)
    if "gid" in query_params and query_params["gid"]:
        return query_params["gid"][0]
    if fragment:
        frag_match = re.search(r"gid=(\d+)", fragment)
        if frag_match:
            return frag_match.group(1)
    return None


def validate_uploaded_file(
    filename: str,
    size_bytes: int,
    max_size_mb: int = 25,
) -> ValidationResult:
    """Validate uploaded spreadsheet filename, extension, and file size."""
    clean_name = (filename or "").strip()
    if not clean_name:
        return ValidationResult(is_valid=False, message="No file name provided.")

    ext = Path(clean_name).suffix.lower()
    if ext not in SUPPORTED_SPREADSHEET_EXTENSIONS:
        allowed = ", ".join(SUPPORTED_SPREADSHEET_EXTENSIONS)
        return ValidationResult(
            is_valid=False,
            message=f"Unsupported file format '{ext or 'unknown'}'. Allowed: {allowed}.",
        )

    if size_bytes <= 0:
        return ValidationResult(is_valid=False, message="Uploaded file is empty (0 bytes).")

    max_bytes = max_size_mb * 1024 * 1024
    if size_bytes > max_bytes:
        size_mb = size_bytes / (1024 * 1024)
        return ValidationResult(
            is_valid=False,
            message=f"File size ({size_mb:.2f} MB) exceeds maximum limit of {max_size_mb} MB.",
        )

    return ValidationResult(
        is_valid=True,
        message=f"Valid spreadsheet file ({ext}).",
        normalized_value=sanitize_filename(clean_name),
        details={"extension": ext, "size_bytes": size_bytes},
    )


def validate_spreadsheet_dataframe(df: pd.DataFrame) -> ValidationResult:
    """Validate parsed spreadsheet DataFrame structure and completeness."""
    if df is None or df.empty:
        return ValidationResult(
            is_valid=False,
            message="The spreadsheet contains no data rows.",
        )

    if len(df.columns) == 0:
        return ValidationResult(
            is_valid=False,
            message="The spreadsheet contains no columns.",
        )

    columns = [str(col) for col in df.columns]
    warnings: list[str] = []

    unnamed_cols = [col for col in columns if col.startswith("Unnamed:") or not col.strip()]
    if unnamed_cols:
        warnings.append(
            f"Found {len(unnamed_cols)} unnamed column(s): {', '.join(unnamed_cols[:5])}."
        )

    # Check completely empty rows
    empty_rows = int(df.isna().all(axis=1).sum())
    if empty_rows > 0:
        warnings.append(f"Detected {empty_rows} completely blank row(s) that will be skipped.")

    total_cells = int(df.shape[0] * df.shape[1])
    missing_cells = int(df.isna().sum().sum())
    completeness = ((total_cells - missing_cells) / total_cells * 100.0) if total_cells else 0.0

    return ValidationResult(
        is_valid=True,
        message=f"Loaded {len(df)} record(s) across {len(columns)} column(s).",
        warnings=warnings,
        details={
            "row_count": int(len(df)),
            "column_count": int(len(columns)),
            "empty_rows": empty_rows,
            "missing_cells": missing_cells,
            "completeness_pct": round(completeness, 1),
        },
    )


def sanitize_filename(filename: str) -> str:
    """Return a filesystem-safe filename preserving extension."""
    path = Path(filename)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", path.stem).strip("._") or "spreadsheet"
    suffix = path.suffix.lower()
    return f"{stem}{suffix}"
