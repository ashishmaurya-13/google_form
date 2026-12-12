"""Tests for URL, uploaded file, and DataFrame validators (`services.validation`)."""

from __future__ import annotations

import unittest

import pandas as pd

from services.validation import (
    sanitize_filename,
    validate_automation_name,
    validate_google_form_url,
    validate_google_sheet_url,
    validate_spreadsheet_dataframe,
    validate_uploaded_file,
)


class TestValidation(unittest.TestCase):
    """Validate URL normalization, file limits, and DataFrame checks."""

    def test_validate_automation_name(self) -> None:
        self.assertFalse(validate_automation_name("").is_valid)
        self.assertFalse(validate_automation_name("ab").is_valid)
        res = validate_automation_name("  Quarterly Intake  ")
        self.assertTrue(res.is_valid)
        self.assertEqual(res.normalized_value, "Quarterly Intake")

    def test_validate_google_form_url_variants(self) -> None:
        standard = validate_google_form_url(
            "https://docs.google.com/forms/d/e/1FAIpQLScExample123/viewform?usp=sf_link"
        )
        self.assertTrue(standard.is_valid)
        self.assertEqual(standard.details["form_id"], "1FAIpQLScExample123")
        self.assertEqual(standard.warnings, [])

        short = validate_google_form_url("https://forms.gle/AbCdEf12345")
        self.assertTrue(short.is_valid)
        self.assertTrue(short.details["is_short_url"])

        edit_url = validate_google_form_url("https://docs.google.com/forms/d/1AbCDef/edit")
        self.assertTrue(edit_url.is_valid)
        self.assertTrue(len(edit_url.warnings) > 0)

        invalid = validate_google_form_url("https://example.com/not-a-form")
        self.assertFalse(invalid.is_valid)

    def test_validate_google_sheet_url(self) -> None:
        valid = validate_google_sheet_url(
            "https://docs.google.com/spreadsheets/d/1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms/edit#gid=12345"
        )
        self.assertTrue(valid.is_valid)
        self.assertEqual(
            valid.details["spreadsheet_id"],
            "1BxiMVs0XRA5nFMdKvBdBZjgmUUqptlbs74OgvE2upms",
        )
        self.assertEqual(valid.details["gid"], "12345")

        bad = validate_google_sheet_url("ftp://docs.google.com/spreadsheets/d/123")
        self.assertFalse(bad.is_valid)

    def test_validate_uploaded_file(self) -> None:
        ok = validate_uploaded_file("contacts.xlsx", 2048, max_size_mb=10)
        self.assertTrue(ok.is_valid)

        bad_ext = validate_uploaded_file("archive.zip", 1024)
        self.assertFalse(bad_ext.is_valid)

        empty = validate_uploaded_file("empty.csv", 0)
        self.assertFalse(empty.is_valid)

        too_big = validate_uploaded_file("huge.xlsx", 30 * 1024 * 1024, max_size_mb=25)
        self.assertFalse(too_big.is_valid)

    def test_validate_spreadsheet_dataframe(self) -> None:
        empty_df = pd.DataFrame()
        self.assertFalse(validate_spreadsheet_dataframe(empty_df).is_valid)

        df = pd.DataFrame(
            {
                "Name": ["Alice", "Bob"],
                "Email": ["alice@example.com", None],
            }
        )
        res = validate_spreadsheet_dataframe(df)
        self.assertTrue(res.is_valid)
        self.assertEqual(res.details["row_count"], 2)
        self.assertEqual(res.details["column_count"], 2)
        self.assertEqual(res.details["completeness_pct"], 75.0)

    def test_sanitize_filename(self) -> None:
        self.assertEqual(sanitize_filename("my survey (final)!.xlsx"), "my_survey_final.xlsx")


if __name__ == "__main__":
    unittest.main()
