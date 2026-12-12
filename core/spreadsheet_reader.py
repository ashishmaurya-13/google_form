"""Spreadsheet ingestion, header detection, and data-integrity preservation."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import openpyxl
import pandas as pd

from config.constants import SourceType
from config.settings import get_settings
from services.google_sheets import GoogleSheetsService
from services.logger import get_logger
from services.validation import (
    ValidationResult,
    sanitize_filename,
    validate_spreadsheet_dataframe,
    validate_uploaded_file,
)

logger = get_logger(__name__)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_RE = re.compile(r"^\+?[\d\s().-]{7,20}$")
_INT_RE = re.compile(r"^-?\d+$")
_DECIMAL_RE = re.compile(r"^-?\d+\.\d+$")
_DATE_LIKE_RE = re.compile(
    r"^(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{2,4}|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})$"
)
_TIME_LIKE_RE = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AaPp][Mm])?$")


def _stringify_cell(value: Any) -> str:
    """Convert a raw Excel/CSV cell to string while preserving leading zeros and phone IDs."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, dt.datetime):
        if value.hour == 0 and value.minute == 0 and value.second == 0:
            return value.strftime("%Y-%m-%d")
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, dt.date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, dt.time):
        return value.strftime("%H:%M")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if pd.isna(value):
            return ""
        if value.is_integer():
            return str(int(value))
        return repr(value) if "e" in str(value).lower() else str(value)

    text = str(value).strip()
    if text.lower() in {"nan", "none", "nat"}:
        return ""
    return text


def _deduplicate_headers(raw_headers: list[str]) -> list[str]:
    """Ensure every column header is non-empty and unique."""
    seen: dict[str, int] = {}
    cleaned: list[str] = []
    for idx, raw in enumerate(raw_headers, start=1):
        base = raw.strip() or f"Unnamed_{idx}"
        count = seen.get(base, 0) + 1
        seen[base] = count
        cleaned.append(base if count == 1 else f"{base}_{count}")
    return cleaned


def _detect_header_row_index(raw_rows: list[list[str]], max_scan: int = 10) -> int:
    """Identify the most likely header row index within the top `max_scan` rows."""
    if not raw_rows:
        return 0
    best_idx = 0
    best_score = -1
    for idx, row in enumerate(raw_rows[:max_scan]):
        non_empty = [cell for cell in row if cell.strip()]
        if not non_empty:
            continue
        # Prefer the earliest row that has at least 2 non-empty text labels
        alpha_cells = sum(1 for cell in non_empty if any(ch.isalpha() for ch in cell))
        score = len(non_empty) * 2 + alpha_cells
        if len(non_empty) >= 2 and alpha_cells >= 1:
            return idx
        if score > best_score:
            best_score = score
            best_idx = idx
    return best_idx


def _infer_column_types(df: pd.DataFrame) -> dict[str, str]:
    """Infer semantic data types per column from non-empty string values."""
    types: dict[str, str] = {}
    for col in df.columns:
        vals = [str(v).strip() for v in df[col].tolist() if str(v).strip()]
        if not vals:
            types[str(col)] = "empty"
            continue

        sample = vals[:50]
        n = len(sample)
        if sum(1 for v in sample if _EMAIL_RE.match(v)) / n >= 0.7:
            types[str(col)] = "email"
        elif sum(1 for v in sample if _DATE_LIKE_RE.match(v)) / n >= 0.7:
            types[str(col)] = "date"
        elif sum(1 for v in sample if _TIME_LIKE_RE.match(v)) / n >= 0.7:
            types[str(col)] = "time"
        elif sum(1 for v in sample if _PHONE_RE.match(v) and sum(c.isdigit() for c in v) >= 7) / n >= 0.7:
            # Distinguish leading-zero/short numeric IDs vs phone numbers when possible
            avg_digits = sum(sum(c.isdigit() for c in v) for v in sample) / n
            types[str(col)] = "phone" if avg_digits >= 9 or any(v.startswith("+") for v in sample) else "numeric_id"
        elif sum(1 for v in sample if _INT_RE.match(v)) / n >= 0.8:
            if any(v.startswith("0") and len(v) > 1 for v in sample):
                types[str(col)] = "string_id"
            else:
                types[str(col)] = "integer"
        elif sum(1 for v in sample if _DECIMAL_RE.match(v)) / n >= 0.8:
            types[str(col)] = "decimal"
        elif sum(1 for v in sample if v.lower() in {"true", "false", "yes", "no"}) / n >= 0.8:
            types[str(col)] = "boolean"
        else:
            types[str(col)] = "text"
    return types


@dataclass
class SpreadsheetData:
    """Normalized spreadsheet container used across the UI and pipeline."""

    dataframe: pd.DataFrame
    columns: list[str]
    row_count: int
    source_type: str
    source_reference: str
    sheet_names: list[str] = field(default_factory=list)
    active_sheet: str = ""
    validation: ValidationResult | None = None
    total_raw_rows: int = 0
    empty_row_count: int = 0
    duplicate_row_count: int = 0
    duplicate_row_numbers: list[int] = field(default_factory=list)
    empty_cell_count: int = 0
    column_types: dict[str, str] = field(default_factory=dict)
    row_numbers: list[int] = field(default_factory=list)
    header_row_number: int = 1

    def preview_records(self, limit: int = 5) -> list[dict[str, Any]]:
        """Return the top `limit` rows as plain dictionaries."""
        if self.dataframe.empty:
            return []
        return self.dataframe.head(limit).fillna("").to_dict(orient="records")

    def to_records(self) -> list[dict[str, Any]]:
        """Return all valid rows paired with their original 1-based source row number."""
        if self.dataframe.empty:
            return []
        raw_dicts = self.dataframe.fillna("").to_dict(orient="records")
        row_nums = (
            self.row_numbers
            if len(self.row_numbers) == len(raw_dicts)
            else list(range(self.header_row_number + 1, self.header_row_number + 1 + len(raw_dicts)))
        )
        return [
            {"source_row": row_num, "values": row_dict}
            for row_num, row_dict in zip(row_nums, raw_dicts)
        ]

    def sample_values(self) -> dict[str, str]:
        """Return the first non-empty sample value per column."""
        samples: dict[str, str] = {}
        for col in self.columns:
            non_empty = [
                str(v).strip()
                for v in self.dataframe[col].tolist()
                if str(v).strip() and str(v).strip().lower() != "nan"
            ]
            samples[col] = non_empty[0] if non_empty else ""
        return samples

    def sample_values_multi(self, limit: int = 5) -> dict[str, list[str]]:
        """Return up to `limit` non-empty sample values per column."""
        samples: dict[str, list[str]] = {}
        for col in self.columns:
            non_empty = [
                str(v).strip()
                for v in self.dataframe[col].tolist()
                if str(v).strip() and str(v).strip().lower() != "nan"
            ]
            samples[col] = non_empty[:limit]
        return samples

    def metadata_summary(self) -> dict[str, Any]:
        """Return JSON-serializable spreadsheet metadata for SQLite persistence."""
        return {
            "source_type": self.source_type,
            "source_reference": self.source_reference,
            "active_sheet": self.active_sheet,
            "sheet_names": list(self.sheet_names),
            "header_row_number": self.header_row_number,
            "total_raw_rows": self.total_raw_rows,
            "total_valid_records": self.row_count,
            "empty_row_count": self.empty_row_count,
            "duplicate_row_count": self.duplicate_row_count,
            "duplicate_row_numbers": list(self.duplicate_row_numbers),
            "empty_cell_count": self.empty_cell_count,
            "column_types": dict(self.column_types),
            "columns": list(self.columns),
        }


class SpreadsheetReader:
    """Reads, validates, and persists uploaded Excel/CSV files and Google Sheets."""

    def __init__(self, upload_dir: Path | None = None) -> None:
        settings = get_settings()
        self.upload_dir = Path(upload_dir or settings.upload_dir)
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        self.max_upload_size_mb = settings.max_upload_size_mb

    def save_uploaded_bytes(self, filename: str, content: bytes) -> Path:
        """Persist uploaded spreadsheet bytes into `data/uploads/`."""
        validation = validate_uploaded_file(
            filename=filename,
            size_bytes=len(content),
            max_size_mb=self.max_upload_size_mb,
        )
        if not validation.is_valid:
            raise ValueError(validation.message)

        safe_name = validation.normalized_value or sanitize_filename(filename)
        timestamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S")
        target_path = self.upload_dir / f"{timestamp}_{safe_name}"
        target_path.write_bytes(content)
        logger.info("Saved uploaded spreadsheet to %s (%d bytes).", target_path, len(content))
        return target_path

    def get_excel_sheet_names(self, file_path: Path | str) -> list[str]:
        """List worksheet names inside an Excel workbook."""
        path = Path(file_path)
        if not path.exists():
            raise FileNotFoundError(f"Spreadsheet file not found: {path}")

        suffix = path.suffix.lower()
        if suffix == ".csv":
            return ["CSV"]

        if suffix == ".xlsx":
            workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
            try:
                return list(workbook.sheetnames)
            finally:
                workbook.close()

        # Legacy `.xls` via pandas (requires xlrd if `.xls` is used)
        try:
            excel_file = pd.ExcelFile(path)
            return [str(name) for name in excel_file.sheet_names]
        except ImportError as exc:
            raise ImportError(
                "Reading legacy .xls files requires `xlrd`. Convert to .xlsx or .csv, or install xlrd."
            ) from exc

    def read_file(
        self,
        file_path: Path | str,
        sheet_name: str | None = None,
    ) -> SpreadsheetData:
        """Load an Excel or CSV file into a validated `SpreadsheetData` object."""
        path = Path(file_path)
        if not path.exists():
            raise FileNotFoundError(f"Spreadsheet file not found: {path}")

        suffix = path.suffix.lower()
        if suffix == ".csv":
            raw_df = self._read_csv_with_fallback(path)
            raw_rows = raw_df.values.tolist()
            sheet_names = ["CSV"]
            active_sheet = "CSV"
            source_type = SourceType.CSV_UPLOAD.value
            return self._build_spreadsheet_data(
                raw_rows=raw_rows,
                source_type=source_type,
                source_reference=str(path),
                sheet_names=sheet_names,
                active_sheet=active_sheet,
            )

        if suffix == ".xlsx":
            sheet_names = self.get_excel_sheet_names(path)
            active_sheet = (
                sheet_name if sheet_name in sheet_names else (sheet_names[0] if sheet_names else "")
            )
            raw_rows = self._read_xlsx_rows(path, active_sheet)
            return self._build_spreadsheet_data(
                raw_rows=raw_rows,
                source_type=SourceType.EXCEL_UPLOAD.value,
                source_reference=str(path),
                sheet_names=sheet_names,
                active_sheet=active_sheet,
            )

        if suffix == ".xls":
            sheet_names = self.get_excel_sheet_names(path)
            active_sheet = (
                sheet_name if sheet_name in sheet_names else (sheet_names[0] if sheet_names else "")
            )
            try:
                raw_df = pd.read_excel(
                    path,
                    sheet_name=active_sheet or 0,
                    header=None,
                    dtype=str,
                    keep_default_na=False,
                )
            except ImportError as exc:
                raise ImportError(
                    "Reading legacy .xls files requires `xlrd`. Convert to .xlsx or .csv, or install xlrd."
                ) from exc
            raw_rows = raw_df.values.tolist()
            return self._build_spreadsheet_data(
                raw_rows=raw_rows,
                source_type=SourceType.EXCEL_UPLOAD.value,
                source_reference=str(path),
                sheet_names=sheet_names,
                active_sheet=active_sheet,
            )

        raise ValueError(f"Unsupported spreadsheet extension: {suffix}")

    def read_google_sheet(
        self,
        url: str,
        sheet_name: str | None = None,
        credentials_path: Path | None = None,
    ) -> tuple[SpreadsheetData | None, str]:
        """Fetch and validate a Google Sheet URL via `GoogleSheetsService`."""
        service = GoogleSheetsService(credentials_path=credentials_path)
        result = service.fetch_from_url(url=url, sheet_name=sheet_name)
        if not result.success or result.dataframe is None:
            return None, result.message

        raw_df = result.dataframe.fillna("")
        raw_rows = [list(raw_df.columns)] + raw_df.values.tolist()
        data = self._build_spreadsheet_data(
            raw_rows=raw_rows,
            source_type=SourceType.GOOGLE_SHEETS.value,
            source_reference=url.strip(),
            sheet_names=result.sheet_names,
            active_sheet=result.active_sheet or "",
        )
        return data, result.message

    @staticmethod
    def _read_xlsx_rows(path: Path, sheet_name: str) -> list[list[Any]]:
        workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            ws = workbook[sheet_name] if sheet_name in workbook.sheetnames else workbook.active
            return [list(row) for row in ws.iter_rows(values_only=True)]
        finally:
            workbook.close()

    @staticmethod
    def _read_csv_with_fallback(path: Path) -> pd.DataFrame:
        for encoding in ("utf-8", "utf-8-sig", "latin-1"):
            try:
                return pd.read_csv(
                    path,
                    encoding=encoding,
                    header=None,
                    dtype=str,
                    keep_default_na=False,
                )
            except UnicodeDecodeError:
                continue
        return pd.read_csv(
            path,
            encoding="utf-8",
            errors="replace",
            header=None,
            dtype=str,
            keep_default_na=False,
        )

    def _build_spreadsheet_data(
        self,
        raw_rows: list[list[Any]],
        source_type: str,
        source_reference: str,
        sheet_names: list[str],
        active_sheet: str,
    ) -> SpreadsheetData:
        """Normalize raw row matrix with header detection, empty/duplicate stats, and row tracking."""
        str_rows = [[_stringify_cell(cell) for cell in row] for row in raw_rows]

        # Trim trailing completely empty columns across the matrix
        max_cols = max((len(r) for r in str_rows), default=0)
        if max_cols == 0:
            empty_df = pd.DataFrame()
            return SpreadsheetData(
                dataframe=empty_df,
                columns=[],
                row_count=0,
                source_type=source_type,
                source_reference=source_reference,
                sheet_names=sheet_names,
                active_sheet=active_sheet,
                validation=validate_spreadsheet_dataframe(empty_df),
            )

        padded = [r + [""] * (max_cols - len(r)) for r in str_rows]
        non_empty_col_indices = [
            c_idx
            for c_idx in range(max_cols)
            if any(row[c_idx].strip() for row in padded)
        ]
        if not non_empty_col_indices:
            empty_df = pd.DataFrame()
            return SpreadsheetData(
                dataframe=empty_df,
                columns=[],
                row_count=0,
                source_type=source_type,
                source_reference=source_reference,
                sheet_names=sheet_names,
                active_sheet=active_sheet,
                validation=validate_spreadsheet_dataframe(empty_df),
            )

        last_col_idx = max(non_empty_col_indices) + 1
        trimmed_rows = [r[:last_col_idx] for r in padded]

        header_idx = _detect_header_row_index(trimmed_rows)
        header_row_number = header_idx + 1
        headers = _deduplicate_headers(trimmed_rows[header_idx])
        data_rows = trimmed_rows[header_idx + 1 :]

        total_raw_rows = len(data_rows)
        empty_row_count = 0
        valid_rows: list[list[str]] = []
        row_numbers: list[int] = []
        seen_row_tuples: set[tuple[str, ...]] = set()
        duplicate_row_numbers: list[int] = []

        for offset, row in enumerate(data_rows, start=header_row_number + 1):
            if not any(cell.strip() for cell in row):
                empty_row_count += 1
                continue
            row_tuple = tuple(cell.strip() for cell in row)
            if row_tuple in seen_row_tuples:
                duplicate_row_numbers.append(offset)
            else:
                seen_row_tuples.add(row_tuple)
            valid_rows.append(row)
            row_numbers.append(offset)

        df = pd.DataFrame(valid_rows, columns=headers)
        empty_cell_count = sum(
            1
            for row in valid_rows
            for cell in row
            if not cell.strip()
        )
        column_types = _infer_column_types(df)

        # Build validation dataframe where empty strings are treated as missing for completeness stats
        validation_df = df.replace("", pd.NA)
        validation = validate_spreadsheet_dataframe(validation_df)
        if empty_row_count > 0:
            validation.warnings.append(
                f"Skipped {empty_row_count} completely blank row(s) while preserving original row numbers."
            )
        if duplicate_row_numbers:
            validation.warnings.append(
                f"Detected {len(duplicate_row_numbers)} duplicate row(s) at row(s): "
                f"{', '.join(str(n) for n in duplicate_row_numbers[:10])}."
            )

        logger.info(
            "Parsed %s (%s): %d valid record(s), %d column(s), %d empty row(s), %d duplicate(s).",
            Path(source_reference).name if source_type != SourceType.GOOGLE_SHEETS.value else "GoogleSheet",
            active_sheet,
            len(df),
            len(headers),
            empty_row_count,
            len(duplicate_row_numbers),
        )

        return SpreadsheetData(
            dataframe=df,
            columns=headers,
            row_count=int(len(df)),
            source_type=source_type,
            source_reference=source_reference,
            sheet_names=sheet_names,
            active_sheet=active_sheet,
            validation=validation,
            total_raw_rows=total_raw_rows,
            empty_row_count=empty_row_count,
            duplicate_row_count=len(duplicate_row_numbers),
            duplicate_row_numbers=duplicate_row_numbers,
            empty_cell_count=empty_cell_count,
            column_types=column_types,
            row_numbers=row_numbers,
            header_row_number=header_row_number,
        )
