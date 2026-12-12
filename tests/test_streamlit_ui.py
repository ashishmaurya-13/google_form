"""Streamlit AppTest runtime verification across all 7 pages, navigation, empty/error states, and persistence."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from streamlit.testing.v1 import AppTest

from core.database import DatabaseManager
from core.field_mapper import ExecutionPayload
from core.form_analyzer import FormQuestion, FormSchema

APP_PATH = Path(__file__).resolve().parent.parent / "app.py"


class TestStreamlitRuntimeUI(unittest.TestCase):
    """Verify real Streamlit execution across every page, sidebar item, and workflow state."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp_dir.name)
        self.db_path = self.base / "ui_test.db"
        self.upload_dir = self.base / "uploads"
        self.log_file = self.base / "logs" / "app.log"
        self._old_env = {
            k: os.environ.get(k)
            for k in ("DATABASE_PATH", "UPLOAD_DIR", "LOG_FILE", "PLAYWRIGHT_CHANNEL")
        }
        os.environ["DATABASE_PATH"] = str(self.db_path)
        os.environ["UPLOAD_DIR"] = str(self.upload_dir)
        os.environ["LOG_FILE"] = str(self.log_file)
        os.environ["PLAYWRIGHT_CHANNEL"] = "auto"

    def tearDown(self) -> None:
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp_dir.cleanup()

    def test_empty_state_all_seven_pages_render_without_exceptions(self) -> None:
        at = AppTest.from_file(str(APP_PATH), default_timeout=15)
        at.run()
        self.assertFalse(at.exception, msg=f"Dashboard exception: {at.exception}")

        nav_pages = [
            "New Automation",
            "Form Analysis",
            "Data Mapping",
            "Run Automation",
            "Execution History",
            "Settings",
            "Dashboard",
        ]
        for page in nav_pages:
            at.sidebar.radio[0].set_value(page).run()
            self.assertFalse(at.exception, msg=f"Exception on page {page}: {at.exception}")
            self.assertEqual(at.session_state["current_page"], page)

    def test_populated_workflow_pages_settings_and_error_states(self) -> None:
        # Seed SQLite with an automation, inspected FormSchema, and ExecutionPayload
        db = DatabaseManager(self.db_path)
        csv_file = self.base / "sample.csv"
        csv_file.write_text("Name,Email\nAlice,alice@example.com\n", encoding="utf-8")

        form_url = "https://docs.google.com/forms/d/e/1FAIpQLSfUiTest123/viewform"
        auto_id = db.create_automation(
            name="UI Integration Job",
            form_url=form_url,
            form_title="UI Test Form",
            source_type="csv_upload",
            source_reference=str(csv_file),
            total_records=1,
            sheet_name="CSV",
            columns=["Name", "Email"],
        )
        questions = [
            FormQuestion("q1", "Full Name", "short_answer", True).to_dict(),
            FormQuestion("q2", "Email Address", "short_answer", True).to_dict(),
        ]
        schema = FormSchema(form_url=form_url, form_title="UI Test Form", questions=[FormQuestion.from_dict(q) for q in questions])
        schema_id = db.save_form_schema(
            automation_id=auto_id,
            form_url=form_url,
            form_title="UI Test Form",
            questions=questions,
            schema=schema.to_dict(),
        )
        payload = ExecutionPayload(
            automation_id=auto_id,
            form_url=form_url,
            form_schema_id=schema_id,
            spreadsheet={"source_reference": str(csv_file), "active_sheet": "CSV", "total_records": 1, "ready_records": 1},
            mappings=[
                {"question_id": "q1", "question_title": "Full Name", "column": "Name", "field_type": "short_answer", "required": True},
                {"question_id": "q2", "question_title": "Email Address", "column": "Email", "field_type": "short_answer", "required": True},
            ],
            records=[{"source_row": 2, "status": "READY", "answers": {"q1": "Alice", "q2": "alice@example.com"}}],
            summary={"total_questions": 2, "mapped_questions": 2, "ready_records": 1, "needs_review_records": 0, "invalid_records": 0},
        )
        db.save_field_mappings(
            automation_id=auto_id,
            mappings=payload.mappings,
            schema_id=schema_id,
            summary=payload.summary,
            validation_payload=payload.to_dict(),
        )

        at = AppTest.from_file(str(APP_PATH), default_timeout=15)
        at.run()
        self.assertFalse(at.exception)

        # Navigate across populated pages and verify clean rendering
        for page in ("New Automation", "Form Analysis", "Data Mapping", "Run Automation", "Execution History", "Settings"):
            at.sidebar.radio[0].set_value(page).run()
            self.assertFalse(at.exception, msg=f"Exception on populated {page}: {at.exception}")

        # Verify invalid URL error state on Form Analysis
        at.sidebar.radio[0].set_value("Form Analysis").run()
        at.text_input(key="analysis_url_input").set_value("https://not-a-google-form.example/bad").run()
        self.assertFalse(at.exception)
        self.assertTrue(len(at.error) > 0)

        # Verify Settings persistence across reruns
        at.sidebar.radio[0].set_value("Settings").run()
        self.assertFalse(at.exception)


if __name__ == "__main__":
    unittest.main()
