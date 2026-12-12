"""Real-browser Playwright integration & full end-to-end synthetic workflow tests."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from config.constants import ExecutionSessionStatus, SubmissionOutcome
from core.browser_manager import BrowserManager
from core.database import DatabaseManager
from core.execution_engine import ExecutionEngine
from core.field_mapper import FieldMapper
from core.form_analyzer import FormAnalyzer
from core.form_filler import FormFiller
from core.spreadsheet_reader import SpreadsheetReader

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


class TestRealBrowserE2EWorkflow(unittest.TestCase):
    """End-to-end tests exercising FormAnalyzer -> SpreadsheetReader -> FieldMapper -> FormFiller -> ExecutionEngine."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp_dir.name)
        self.db_path = self.base / "e2e.db"
        self.db = DatabaseManager(self.db_path)
        self.reader = SpreadsheetReader(upload_dir=self.base / "uploads")
        self.mapper = FieldMapper()

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_real_browser_e2e_pipeline_with_authorized_browser(self) -> None:
        browser_mgr = BrowserManager(browser_engine="chromium", headless=True, timeout_ms=15000, browser_channel="auto")
        browser_mgr.screenshot_dir = self.base / "screenshots"

        # 1. Analyze local multi-section HTML fixture with real Playwright
        # Note: Section 1 has required fields, so FormAnalyzer safely extracts Section 1 (partial),
        # while we also inspect the full 2-section schema when analyzing an un-gated copy or full fixture.
        e2e_fixture_url = (FIXTURES_DIR / "e2e_google_form.html").as_uri()
        analyzer = FormAnalyzer(browser_manager=browser_mgr)
        partial_schema = analyzer.analyze(e2e_fixture_url, allow_local_fixture=True)

        self.assertEqual(partial_schema.analysis_status, "partial")
        self.assertEqual(partial_schema.form_title, "E2E Registration Survey")
        self.assertEqual(partial_schema.total_questions, 5)  # Section 1 questions safely extracted

        # Also inspect the full 2-section schema via an unlocked copy (simulating accessible sections)
        unlocked_html = self.base / "e2e_unlocked.html"
        raw_html = (FIXTURES_DIR / "e2e_google_form.html").read_text(encoding="utf-8")
        unlocked_html.write_text(
            raw_html.replace("if (!name || !email || !phone || !dept)", "if (false)"),
            encoding="utf-8",
        )
        full_schema = analyzer.analyze(unlocked_html.as_uri(), allow_local_fixture=True)
        self.assertEqual(full_schema.analysis_status, "completed")
        self.assertEqual(full_schema.total_sections, 2)
        self.assertEqual(full_schema.total_questions, 11)

        # Point schema back to gated e2e fixture to verify required-field validation in real browser!
        full_schema.form_url = e2e_fixture_url

        # 2. Import synthetic 6-record CSV (valid READY, missing required, invalid choice, duplicate row, optional omitted)
        csv_path = self.base / "e2e_records.csv"
        csv_lines = [
            "Name,Email,Phone,Notes,Branch,Experience,Tracks,Start Date,Time,RatingScore,Skill Matrix",
            # Row 2: READY (all fields populated, leading-zero phone preserved)
            "Alice Johnson,ALICE@EXAMPLE.COM,0987654321,Excited to join,CSE,Senior,AI & ML; Cloud,15 May 2026,2:30 PM,5,Python=Advanced",
            # Row 3: READY (optional fields blank)
            "Bob Carter,bob@example.com,0911112222,,IT,Junior,,2026-06-01,,,",
            # Row 4: INVALID (missing required Full Name)
            ",missing@example.com,0922223333,No name,ECE,Junior,Cloud,2026-06-02,10:00,4,Python=Beginner",
            # Row 5: INVALID (invalid option 'Principal' for Experience Level)
            "Cara Diaz,cara@example.com,0933334444,Bad choice,CSE,Principal,Security,2026-06-03,11:00,3,Python=Beginner",
            # Row 6: Duplicate of Row 2 data (different source_row=6, same data -> SpreadsheetReader flags duplicate)
            "Alice Johnson,ALICE@EXAMPLE.COM,0987654321,Excited to join,CSE,Senior,AI & ML; Cloud,15 May 2026,2:30 PM,5,Python=Advanced",
            # Row 7: READY (another unique valid record)
            "Devon Patel,devon@example.com,+91 98765 00001,Optional note,ECE,Senior,Security,2026-07-10,09:15,4,Python=Advanced",
        ]
        csv_path.write_text("\n".join(csv_lines) + "\n", encoding="utf-8")

        sheet_data = self.reader.read_file(csv_path)
        self.assertEqual(sheet_data.row_count, 6)
        self.assertEqual(sheet_data.duplicate_row_count, 1)
        self.assertEqual(sheet_data.to_records()[0]["source_row"], 2)
        self.assertEqual(sheet_data.to_records()[0]["values"]["Phone"], "0987654321")

        # 3. Auto-map + manual override for 'Notes' -> 'Bio Summary' and 'RatingScore' -> 'Satisfaction'
        mappings = self.mapper.auto_map(
            columns=sheet_data.columns,
            questions=full_schema.questions,
            sample_values=sheet_data.sample_values_multi(),
            column_types=sheet_data.column_types,
        )
        q_by_title = {q.title: q for q in full_schema.questions}
        mappings = self.mapper.update_mapping(mappings, q_by_title["Bio Summary"].question_id, "Notes")
        mappings = self.mapper.update_mapping(mappings, q_by_title["Satisfaction"].question_id, "RatingScore")
        mappings = self.mapper.confirm_all_mapped(mappings)

        # 4. Persist Automation, Schema, and ExecutionPayload to SQLite
        auto_id = self.db.create_automation(
            name="E2E Synthetic Batch",
            form_url=e2e_fixture_url,
            form_title=full_schema.form_title,
            source_type=sheet_data.source_type,
            source_reference=sheet_data.source_reference,
            total_records=sheet_data.row_count,
            sheet_name=sheet_data.active_sheet,
            columns=sheet_data.columns,
            spreadsheet_metadata=sheet_data.metadata_summary(),
        )
        schema_id = self.db.save_form_schema(
            automation_id=auto_id,
            form_url=e2e_fixture_url,
            form_title=full_schema.form_title,
            questions=[q.to_dict() for q in full_schema.questions],
            schema=full_schema.to_dict(),
        )
        payload = self.mapper.build_execution_payload(
            automation_id=auto_id,
            form_schema=full_schema,
            spreadsheet_data=sheet_data,
            mappings=mappings,
            form_schema_id=schema_id,
        )
        self.assertEqual(payload.summary["ready_records"], 4)
        self.assertEqual(payload.summary["invalid_records"], 2)

        self.db.save_field_mappings(
            automation_id=auto_id,
            mappings=[m.to_dict() for m in mappings],
            schema_id=schema_id,
            summary=payload.summary,
            validation_payload=payload.to_dict(),
        )

        # 5. Preview mode in REAL Playwright browser (must NOT submit & must NOT store duplicate protection)
        filler = FormFiller(browser_manager=browser_mgr)
        engine = ExecutionEngine(db=self.db, browser_manager=browser_mgr, form_filler=filler)

        preview_summary = engine.run_batch(
            automation_id=auto_id,
            mode="preview",
            delay_sec=0.0,
            allow_local_fixture=True,
        )
        self.assertEqual(preview_summary.status, ExecutionSessionStatus.COMPLETED.value)
        self.assertEqual(preview_summary.success_count, 4)
        self.assertTrue(all(r.dry_run and "Submit NOT clicked" in r.confirmation_evidence for r in preview_summary.results))
        self.assertEqual(self.db.get_record_submissions(auto_id), [])

        # 6. Real mode confirmation gate
        with self.assertRaises(PermissionError):
            engine.run_batch(automation_id=auto_id, mode="real", user_confirmed=False, allow_local_fixture=True)

        # 7. Real submission mode in REAL Playwright browser
        real_summary = engine.run_batch(
            automation_id=auto_id,
            mode="real",
            user_confirmed=True,
            delay_sec=0.0,
            max_retries=1,
            allow_local_fixture=True,
        )
        self.assertEqual(real_summary.status, ExecutionSessionStatus.COMPLETED.value)
        self.assertEqual(real_summary.success_count, 4)
        self.assertEqual(real_summary.failed_count, 0)
        self.assertEqual(real_summary.needs_review_count, 2)  # 2 INVALID rows never submitted

        # 8. Simulated application restart -> history preserved, duplicate protection skips all 4 SUCCESS rows
        restarted_db = DatabaseManager(self.db_path)
        subs = restarted_db.get_record_submissions(auto_id)
        self.assertEqual(len(subs), 4)
        self.assertTrue(all(s["status"] == SubmissionOutcome.SUCCESS.value for s in subs))

        restarted_bm = BrowserManager(browser_channel="auto", headless=True)
        restarted_engine = ExecutionEngine(
            db=restarted_db,
            browser_manager=restarted_bm,
            form_filler=FormFiller(restarted_bm),
        )
        rerun_summary = restarted_engine.run_batch(
            automation_id=auto_id,
            mode="real",
            user_confirmed=True,
            delay_sec=0.0,
            allow_local_fixture=True,
        )
        self.assertEqual(rerun_summary.attempted_count, 0)
        self.assertEqual(rerun_summary.skipped_count, 4)
        self.assertEqual(rerun_summary.success_count, 0)


if __name__ == "__main__":
    unittest.main()
