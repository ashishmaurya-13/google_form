"""Tests for the Playwright Google Form intelligence engine (`core.form_analyzer`)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core.browser_manager import BrowserManager
from core.database import DatabaseManager
from core.form_analyzer import FormAnalyzer, FormQuestion, FormSchema

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


class TestFormAnalyzer(unittest.TestCase):
    """Verify DOM extraction, classification, multi-section traversal, error gates, and DB storage."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp_dir.name)
        self.db = DatabaseManager(self.tmp_path / "test_analyzer.db")

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_invalid_form_url_raises_value_error(self) -> None:
        analyzer = FormAnalyzer()
        with self.assertRaises(ValueError):
            analyzer.analyze("https://example.com/not-a-google-form")

    def test_fixture_extracts_all_types_sections_and_deduplicates(self) -> None:
        fixture_url = (FIXTURES_DIR / "mock_google_form.html").as_uri()
        browser_mgr = BrowserManager(browser_engine="chromium", headless=True, timeout_ms=15000)
        browser_mgr.screenshot_dir = self.tmp_path / "screenshots"
        analyzer = FormAnalyzer(browser_manager=browser_mgr)

        schema = analyzer.analyze(fixture_url, allow_local_fixture=True)

        self.assertEqual(schema.analysis_status, "completed")
        self.assertEqual(schema.form_title, "Registration & Feedback Survey")
        self.assertEqual(schema.total_sections, 2)
        # 13 unique questions (1 duplicate intentionally present in fixture should be deduplicated)
        self.assertEqual(schema.total_questions, 13)

        by_title = {q.title: q for q in schema.questions}
        self.assertEqual(by_title["Full Name"].field_type, "short_answer")
        self.assertTrue(by_title["Full Name"].required)
        self.assertEqual(by_title["Full Name"].section, 1)

        self.assertEqual(by_title["Bio Summary"].field_type, "paragraph")
        self.assertFalse(by_title["Bio Summary"].required)

        self.assertEqual(by_title["Experience Level"].field_type, "multiple_choice")
        self.assertTrue(by_title["Experience Level"].required)
        self.assertEqual(
            by_title["Experience Level"].options,
            ["Junior", "Mid-Level", "Senior", "Other"],
        )
        self.assertTrue(by_title["Experience Level"].validation.get("has_other_option"))

        self.assertEqual(by_title["Preferred Tracks"].field_type, "checkboxes")
        self.assertEqual(by_title["Preferred Tracks"].options, ["AI & ML", "Cloud", "Security"])

        self.assertEqual(by_title["Department"].field_type, "dropdown")
        self.assertEqual(by_title["Department"].options, ["CSE", "IT", "ECE"])

        self.assertEqual(by_title["Satisfaction"].field_type, "linear_scale")
        self.assertEqual(by_title["Satisfaction"].section, 2)
        self.assertEqual(by_title["Satisfaction"].options, ["1", "2", "3", "4", "5"])
        self.assertEqual(by_title["Satisfaction"].validation.get("low_label"), "Poor")
        self.assertEqual(by_title["Satisfaction"].validation.get("high_label"), "Excellent")

        self.assertEqual(by_title["Star Rating"].field_type, "rating")
        self.assertEqual(by_title["Star Rating"].options, ["1", "2", "3", "4", "5"])

        self.assertEqual(by_title["Start Date"].field_type, "date")
        self.assertTrue(by_title["Start Date"].required)

        self.assertEqual(by_title["Preferred Time"].field_type, "time")

        self.assertEqual(by_title["Skill Matrix"].field_type, "multiple_choice_grid")
        self.assertEqual(by_title["Skill Matrix"].validation.get("rows"), ["Python", "SQL"])
        self.assertEqual(by_title["Skill Matrix"].validation.get("columns"), ["Beginner", "Advanced"])

        self.assertEqual(by_title["Availability Grid"].field_type, "checkbox_grid")
        self.assertEqual(by_title["Availability Grid"].validation.get("rows"), ["Monday", "Tuesday"])
        self.assertEqual(by_title["Availability Grid"].validation.get("columns"), ["Morning", "Evening"])

        self.assertEqual(by_title["Resume Upload"].field_type, "file_upload")
        restrictions = by_title["Resume Upload"].validation.get("file_restrictions", {})
        self.assertEqual(restrictions.get("max_files"), 2)
        self.assertEqual(restrictions.get("max_size"), "10 MB")
        self.assertTrue(restrictions.get("requires_google_signin"))
        self.assertTrue(any("File Upload" in w for w in schema.warnings))

        self.assertEqual(by_title["Custom Interactive Widget"].field_type, "unknown")

        # Verify SQLite persistence and round-trip deserialization
        schema_dict = schema.to_dict()
        row_id = self.db.save_form_schema(
            automation_id=None,
            form_url=schema.form_url,
            form_title=schema.form_title,
            questions=schema_dict["questions"],
            schema=schema_dict,
        )
        self.assertGreater(row_id, 0)
        loaded = self.db.get_form_schema_by_url(schema.form_url)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded["total_questions"], 13)
        self.assertEqual(loaded["total_sections"], 2)

        round_tripped = FormSchema.from_dict(loaded["schema"])
        self.assertEqual(round_tripped.total_questions, 13)
        self.assertIsInstance(round_tripped.questions[0], FormQuestion)

        self.assertTrue(self.db.delete_form_schema(form_url=schema.form_url))
        self.assertIsNone(self.db.get_form_schema_by_url(schema.form_url))

    def test_blocked_section_traversal_stops_safely(self) -> None:
        html_path = self.tmp_path / "required_gate.html"
        html_path.write_text(
            """<!DOCTYPE html>
            <html><body>
              <div role="heading" aria-level="1">Gated Form</div>
              <div role="listitem">
                <div role="heading" aria-level="3">Required Email <span aria-label="Required question">*</span></div>
                <input type="email" aria-required="true" required />
              </div>
              <div id="err" role="alert" style="display:none;">This is a required question</div>
              <div role="button" onclick="document.getElementById('err').style.display='block';">Next</div>
            </body></html>""",
            encoding="utf-8",
        )
        analyzer = FormAnalyzer(BrowserManager(headless=True))
        schema = analyzer.analyze(html_path.as_uri(), allow_local_fixture=True)

        self.assertEqual(schema.analysis_status, "partial")
        self.assertEqual(schema.total_questions, 1)
        self.assertTrue(any("Stopped multi-section traversal safely" in w for w in schema.warnings))

    def test_captcha_and_login_gates_stop_and_capture_screenshot(self) -> None:
        captcha_html = self.tmp_path / "captcha.html"
        captcha_html.write_text(
            """<!DOCTYPE html>
            <html><body>
              <div class="g-recaptcha" data-sitekey="abc"></div>
              <p>Please verify you are human before continuing.</p>
            </body></html>""",
            encoding="utf-8",
        )
        browser_mgr = BrowserManager(headless=True)
        browser_mgr.screenshot_dir = self.tmp_path / "shots"
        analyzer = FormAnalyzer(browser_manager=browser_mgr)

        captcha_schema = analyzer.analyze(captcha_html.as_uri(), allow_local_fixture=True)
        self.assertEqual(captcha_schema.analysis_status, "blocked")
        self.assertTrue(captcha_schema.has_captcha)
        self.assertIsNotNone(captcha_schema.diagnostic_screenshot)
        self.assertTrue(Path(captcha_schema.diagnostic_screenshot).exists())

        login_html = self.tmp_path / "login.html"
        login_html.write_text(
            """<!DOCTYPE html>
            <html><body>
              <h1>You need permission</h1>
              <p>This form can only be viewed by users in the owner's organization.</p>
            </body></html>""",
            encoding="utf-8",
        )
        login_schema = analyzer.analyze(login_html.as_uri(), allow_local_fixture=True)
        self.assertEqual(login_schema.analysis_status, "blocked")
        self.assertTrue(login_schema.requires_login)


if __name__ == "__main__":
    unittest.main()
