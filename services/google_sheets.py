"""Google Sheets API and public CSV export integration service."""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd
import requests

from config.constants import GOOGLE_SHEETS_SCOPES
from config.settings import get_settings
from services.logger import get_logger
from services.validation import validate_google_sheet_url

logger = get_logger(__name__)


@dataclass
class SheetFetchResult:
    """Result returned when fetching data or metadata from Google Sheets."""

    success: bool
    message: str
    dataframe: pd.DataFrame | None = None
    spreadsheet_id: str | None = None
    sheet_names: list[str] = field(default_factory=list)
    active_sheet: str | None = None
    mode: str = "unconfigured"  # "service_account" | "public_export" | "unconfigured"


class GoogleSheetsService:
    """Connects to Google Sheets via Service Account API or public CSV export."""

    def __init__(self, credentials_path: Path | None = None) -> None:
        settings = get_settings()
        self.credentials_path = Path(credentials_path or settings.google_credentials_path)

    def has_credentials(self) -> bool:
        """Check whether a Google service account JSON file exists."""
        return self.credentials_path.exists() and self.credentials_path.is_file()

    def get_integration_status(self) -> dict[str, Any]:
        """Return diagnostic information about Google Sheets API readiness."""
        api_libs_available = self._check_google_libs_available()
        creds_exist = self.has_credentials()
        if creds_exist and api_libs_available:
            status_label = "Authenticated (Service Account Ready)"
            ready = True
        elif creds_exist and not api_libs_available:
            status_label = "Credentials Found (Install google-api-python-client)"
            ready = False
        else:
            status_label = "Public Sheets Mode (No Service Account)"
            ready = True

        return {
            "credentials_present": creds_exist,
            "credentials_path": str(self.credentials_path),
            "api_libraries_installed": api_libs_available,
            "ready_for_public_sheets": True,
            "ready_for_private_sheets": creds_exist and api_libs_available,
            "status_label": status_label,
            "overall_ready": ready,
        }

    @staticmethod
    def get_setup_instructions() -> str:
        """Return clear step-by-step Google Sheets API authentication setup instructions."""
        return (
            "1. Create a Google Cloud project and enable the **Google Sheets API**.\n"
            "2. Create a **Service Account** (IAM & Admin -> Service Accounts) and generate a JSON key.\n"
            "3. Upload the JSON key in **Settings -> Google Sheets API** (or set `GOOGLE_CREDENTIALS_PATH` in `.env`).\n"
            "4. Share your private Google Sheet with the Service Account's `client_email` (Viewer access).\n"
            "5. Alternatively, for public sheets, set sharing to *Anyone with the link can view*."
        )

    def fetch_from_url(
        self,
        url: str,
        sheet_name: str | None = None,
        timeout_sec: int = 15,
    ) -> SheetFetchResult:
        """Fetch records from a Google Sheets URL.

        Uses Service Account API when credentials and Google client libraries are
        available; otherwise falls back to Google Sheets public CSV export.
        """
        validation = validate_google_sheet_url(url)
        if not validation.is_valid:
            return SheetFetchResult(success=False, message=validation.message)

        spreadsheet_id = str(validation.details["spreadsheet_id"])
        explicit_gid = validation.details.get("explicit_gid")
        gid = str(explicit_gid) if explicit_gid else None

        if self.has_credentials() and self._check_google_libs_available():
            try:
                return self._fetch_via_api(spreadsheet_id, sheet_name=sheet_name)
            except Exception as exc:
                logger.warning(
                    "Google Sheets API fetch failed (%s); attempting public CSV export fallback.", exc
                )
                fallback = self._fetch_via_public_csv(
                    spreadsheet_id=spreadsheet_id,
                    gid=gid,
                    timeout_sec=timeout_sec,
                )
                if not fallback.success:
                    return SheetFetchResult(
                        success=False,
                        message=(
                            f"Authenticated Google Sheets API access failed ({exc}) "
                            "and public CSV export is unavailable."
                        ),
                        spreadsheet_id=spreadsheet_id,
                        mode="service_account",
                    )
                return fallback

        return self._fetch_via_public_csv(
            spreadsheet_id=spreadsheet_id,
            gid=gid,
            timeout_sec=timeout_sec,
        )

    def _check_google_libs_available(self) -> bool:
        try:
            import google.oauth2.service_account  # noqa: F401
            import googleapiclient.discovery  # noqa: F401

            return True
        except ImportError:
            return False

    def _fetch_via_api(
        self,
        spreadsheet_id: str,
        sheet_name: str | None = None,
    ) -> SheetFetchResult:
        """Read spreadsheet tabs and values using Google Sheets API v4."""
        from google.oauth2.service_account import Credentials
        from googleapiclient.discovery import build

        creds = Credentials.from_service_account_file(
            str(self.credentials_path),
            scopes=list(GOOGLE_SHEETS_SCOPES),
        )
        service = build("sheets", "v4", credentials=creds, cache_discovery=False)
        meta = service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
        sheets_meta = meta.get("sheets", [])
        sheet_names = [s["properties"]["title"] for s in sheets_meta if "properties" in s]
        if not sheet_names:
            return SheetFetchResult(
                success=False,
                message="No worksheets found inside the Google Spreadsheet.",
                spreadsheet_id=spreadsheet_id,
                mode="service_account",
            )

        target_sheet = sheet_name if sheet_name in sheet_names else sheet_names[0]
        result = (
            service.spreadsheets()
            .values()
            .get(spreadsheetId=spreadsheet_id, range=target_sheet)
            .execute()
        )
        values = result.get("values", [])
        if not values:
            return SheetFetchResult(
                success=False,
                message=f"Worksheet '{target_sheet}' is empty.",
                spreadsheet_id=spreadsheet_id,
                sheet_names=sheet_names,
                active_sheet=target_sheet,
                mode="service_account",
            )

        headers = values[0]
        rows = values[1:]
        normalized_rows = [
            row + [""] * (len(headers) - len(row)) if len(row) < len(headers) else row[: len(headers)]
            for row in rows
        ]
        df = pd.DataFrame(normalized_rows, columns=headers)
        logger.info("Loaded %d rows from Google Sheet %s (%s).", len(df), spreadsheet_id, target_sheet)
        return SheetFetchResult(
            success=True,
            message=f"Loaded {len(df)} row(s) via Google Sheets API ({target_sheet}).",
            dataframe=df,
            spreadsheet_id=spreadsheet_id,
            sheet_names=sheet_names,
            active_sheet=target_sheet,
            mode="service_account",
        )

    def _fetch_via_public_csv(
        self,
        spreadsheet_id: str,
        gid: str | None = None,
        timeout_sec: int = 15,
    ) -> SheetFetchResult:
        """Fetch a publicly shared Google Sheet via CSV export endpoint."""
        export_url = (
            f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/export?format=csv"
        )
        if gid:
            export_url = f"{export_url}&gid={gid}"
        try:
            response = requests.get(export_url, timeout=timeout_sec)
        except requests.RequestException as exc:
            logger.error("Network error fetching Google Sheet %s: %s", spreadsheet_id, exc)
            return SheetFetchResult(
                success=False,
                message=f"Unable to reach Google Sheets: {exc}",
                spreadsheet_id=spreadsheet_id,
                mode="public_export",
            )

        if response.status_code in {401, 403}:
            return SheetFetchResult(
                success=False,
                message=(
                    "Access denied. Either share the Google Sheet as 'Anyone with the link can view' "
                    "or configure a Google Service Account JSON in Settings."
                ),
                spreadsheet_id=spreadsheet_id,
                mode="public_export",
            )

        if response.status_code != 200:
            return SheetFetchResult(
                success=False,
                message=f"Google Sheets returned HTTP {response.status_code}. Verify the URL and permissions.",
                spreadsheet_id=spreadsheet_id,
                mode="public_export",
            )

        content_type = response.headers.get("Content-Type", "").lower()
        if "text/html" in content_type:
            return SheetFetchResult(
                success=False,
                message=(
                    "Sheet appears to require authentication (HTML login page returned). "
                    "Enable public link sharing or configure Service Account credentials."
                ),
                spreadsheet_id=spreadsheet_id,
                mode="public_export",
            )

        try:
            csv_text = response.content.decode("utf-8", errors="replace") if isinstance(response.content, (bytes, bytearray)) else response.text
            df = pd.read_csv(io.StringIO(csv_text), dtype=str, keep_default_na=False)
        except Exception as exc:
            return SheetFetchResult(
                success=False,
                message=f"Failed to parse CSV export from Google Sheets: {exc}",
                spreadsheet_id=spreadsheet_id,
                mode="public_export",
            )

        sheet_label = f"gid:{gid}" if gid else "Default"
        logger.info("Fetched %d rows via public Google Sheets CSV export (%s).", len(df), spreadsheet_id)
        return SheetFetchResult(
            success=True,
            message=f"Loaded {len(df)} row(s) from Google Sheets ({sheet_label}).",
            dataframe=df,
            spreadsheet_id=spreadsheet_id,
            sheet_names=[sheet_label],
            active_sheet=sheet_label,
            mode="public_export",
        )
