"""Tests for Excel, CSV, and Google Sheets ingestion (`core.spreadsheet_reader`)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import openpyxl
import pandas as pd

from core.spreadsheet_reader import SpreadsheetReader
from services.google_sheets import GoogleSheetsService


class TestSpreadsheetReader(unittest.TestCase):
    """Verify Excel/CSV reading, leading-zero preservation, header/duplicate detection, and Sheets handling."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp_dir.name)
        self.reader = SpreadsheetReader(upload_dir=self.base / "uploads")

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_save_and_read_csv_preserves_phone_and_leading_zeros(self) -> None:
        csv_bytes = (
            b"Student ID,Name,Phone,Email\n"
            b"00412,Alice,0987654321,alice@example.com\n"
            b"00413,Bob,+91-9876543210,bob@example.com\n"
            b",,,\n"
            b"00412,Alice,0987654321,alice@example.com\n"
        )
        saved_path = self.reader.save_uploaded_bytes("leads.csv", csv_bytes)
        self.assertTrue(saved_path.exists())

        data = self.reader.read_file(saved_path)
        self.assertEqual(data.row_count, 3)
        self.assertEqual(data.empty_row_count, 1)
        self.assertEqual(data.duplicate_row_count, 1)
        self.assertEqual(data.duplicate_row_numbers, [5])
        self.assertEqual(data.row_numbers, [2, 3, 5])
        self.assertEqual(data.columns, ["Student ID", "Name", "Phone", "Email"])
        self.assertEqual(data.source_type, "csv_upload")

        # Leading zeros and phone numbers preserved as strings without .0
        records = data.to_records()
        self.assertEqual(records[0]["source_row"], 2)
        self.assertEqual(records[0]["values"]["Student ID"], "00412")
        self.assertEqual(records[0]["values"]["Phone"], "0987654321")
        self.assertEqual(records[1]["values"]["Phone"], "+91-9876543210")
        self.assertEqual(data.column_types["Email"], "email")
        self.assertEqual(data.column_types["Phone"], "phone")
        self.assertEqual(data.column_types["Student ID"], "string_id")

    def test_read_multi_sheet_excel_and_header_detection(self) -> None:
        xlsx_path = self.base / "multi.xlsx"
        wb = openpyxl.Workbook()
        ws_users = wb.active
        ws_users.title = "Users"
        ws_users.append(["Full Name", "City"])
        ws_users.append(["Jane Doe", "Austin"])

        ws_orders = wb.create_sheet("Orders")
        # Row 1 is blank, Row 2 is the real header
        ws_orders.append([None, None])
        ws_orders.append(["Order ID", "Total"])
        ws_orders.append(["00101", 45.5])
        ws_orders.append([None, None])
        ws_orders.append(["00102", 99])
        wb.save(xlsx_path)

        sheets = self.reader.get_excel_sheet_names(xlsx_path)
        self.assertEqual(sheets, ["Users", "Orders"])

        orders_data = self.reader.read_file(xlsx_path, sheet_name="Orders")
        self.assertEqual(orders_data.active_sheet, "Orders")
        self.assertEqual(orders_data.header_row_number, 2)
        self.assertEqual(orders_data.row_count, 2)
        self.assertEqual(orders_data.empty_row_count, 1)
        self.assertEqual(orders_data.row_numbers, [3, 5])
        self.assertEqual(orders_data.columns, ["Order ID", "Total"])
        self.assertEqual(orders_data.to_records()[0]["values"]["Order ID"], "00101")
        self.assertEqual(orders_data.to_records()[1]["values"]["Total"], "99")
        self.assertEqual(len(orders_data.preview_records(limit=1)), 1)

    def test_google_sheets_private_denied_never_fabricates_data(self) -> None:
        service = GoogleSheetsService(credentials_path=self.base / "missing_creds.json")
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_resp.headers = {"Content-Type": "text/html"}
        mock_resp.text = "Sign in"

        with patch("services.google_sheets.requests.get", return_value=mock_resp):
            data, msg = self.reader.read_google_sheet(
                "https://docs.google.com/spreadsheets/d/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms/edit",
                credentials_path=self.base / "missing_creds.json",
            )
        self.assertIsNone(data)
        self.assertIn("Access denied", msg)
        self.assertIn("Service Account", service.get_setup_instructions())


if __name__ == "__main__":
    unittest.main()
