"""Tests for SQLite persistence layer (`core.database`)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from config.constants import AutomationStatus, RecordStatus
from core.database import DatabaseManager


class TestDatabaseManager(unittest.TestCase):
    """Verify schema initialization, CRUD, dashboard metrics, and settings."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "test_autofiller.db"
        self.db = DatabaseManager(self.db_path)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_health_and_initial_stats(self) -> None:
        health = self.db.check_health()
        self.assertTrue(health["healthy"])
        stats = self.db.get_dashboard_stats()
        self.assertEqual(stats["total_automations"], 0)
        self.assertEqual(stats["successful_submissions"], 0)
        self.assertEqual(stats["failed_submissions"], 0)

    def test_create_get_update_delete_automation(self) -> None:
        auto_id = self.db.create_automation(
            name="Customer Feedback Import",
            form_url="https://docs.google.com/forms/d/e/abc123/viewform",
            source_type="excel_upload",
            source_reference="data/uploads/feedback.xlsx",
            total_records=25,
            sheet_name="Responses",
            columns=["Full Name", "Email", "Rating"],
            config={"headless": True, "submission_delay_sec": 1.5},
            status=AutomationStatus.READY.value,
        )
        self.assertGreater(auto_id, 0)

        fetched = self.db.get_automation(auto_id)
        self.assertIsNotNone(fetched)
        assert fetched is not None
        self.assertEqual(fetched["name"], "Customer Feedback Import")
        self.assertEqual(fetched["total_records"], 25)
        self.assertEqual(fetched["columns"], ["Full Name", "Email", "Rating"])
        self.assertTrue(fetched["config"]["headless"])

        updated = self.db.update_automation(
            auto_id,
            status=AutomationStatus.COMPLETED.value,
            success_count=20,
            failed_count=5,
        )
        self.assertTrue(updated)

        stats = self.db.get_dashboard_stats()
        self.assertEqual(stats["total_automations"], 1)
        self.assertEqual(stats["total_records_processed"], 25)
        self.assertEqual(stats["successful_submissions"], 20)
        self.assertEqual(stats["failed_submissions"], 5)
        self.assertEqual(stats["success_rate"], 80.0)

        self.assertTrue(self.db.delete_automation(auto_id))
        self.assertIsNone(self.db.get_automation(auto_id))

    def test_schema_mappings_logs_and_settings(self) -> None:
        auto_id = self.db.create_automation(
            name="Event RSVP",
            form_url="https://forms.gle/xyz789",
            source_type="csv_upload",
            source_reference="data/uploads/rsvp.csv",
            total_records=2,
        )

        self.db.save_form_schema(
            automation_id=auto_id,
            form_url="https://forms.gle/xyz789",
            form_title="Annual Summit RSVP",
            questions=[{"question_id": "q1", "title": "Name", "field_type": "short_text"}],
        )
        schema = self.db.get_form_schema(auto_id)
        self.assertIsNotNone(schema)
        assert schema is not None
        self.assertEqual(schema["form_title"], "Annual Summit RSVP")
        self.assertEqual(len(schema["questions"]), 1)

        self.db.save_field_mappings(
            automation_id=auto_id,
            mappings=[{"source_column": "Name", "question_id": "q1", "confidence": 0.99}],
        )
        mappings = self.db.get_field_mappings(auto_id)
        self.assertEqual(len(mappings), 1)
        self.assertEqual(mappings[0]["source_column"], "Name")

        self.db.add_execution_log(
            automation_id=auto_id,
            record_index=0,
            status=RecordStatus.SUCCESS.value,
            record_summary="Alice",
            duration_ms=420,
        )
        logs = self.db.get_execution_logs(automation_id=auto_id)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["status"], "success")

        self.db.set_many_settings({"headless": False, "max_retries": 4})
        all_settings = self.db.get_all_settings()
        self.assertFalse(all_settings["headless"])
        self.assertEqual(all_settings["max_retries"], 4)

    def test_legacy_form_schemas_migration(self) -> None:
        import sqlite3

        legacy_db_path = Path(self.tmp_dir.name) / "legacy.db"
        conn = sqlite3.connect(str(legacy_db_path))
        conn.executescript(
            """
            CREATE TABLE automations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                form_url TEXT NOT NULL,
                form_title TEXT DEFAULT '',
                source_type TEXT NOT NULL,
                source_reference TEXT NOT NULL,
                sheet_name TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'draft',
                total_records INTEGER NOT NULL DEFAULT 0,
                success_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                columns_json TEXT NOT NULL DEFAULT '[]',
                config_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT
            );
            CREATE TABLE form_schemas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                automation_id INTEGER NOT NULL,
                form_url TEXT NOT NULL,
                form_title TEXT DEFAULT '',
                questions_json TEXT NOT NULL DEFAULT '[]',
                inspected_at TEXT NOT NULL,
                FOREIGN KEY (automation_id) REFERENCES automations(id) ON DELETE CASCADE
            );
            CREATE TABLE field_mappings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                automation_id INTEGER NOT NULL,
                mappings_json TEXT NOT NULL DEFAULT '[]',
                updated_at TEXT NOT NULL,
                FOREIGN KEY (automation_id) REFERENCES automations(id) ON DELETE CASCADE
            );
            CREATE TABLE execution_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                automation_id INTEGER NOT NULL,
                record_index INTEGER NOT NULL,
                record_summary TEXT DEFAULT '',
                status TEXT NOT NULL,
                error_message TEXT DEFAULT '',
                duration_ms INTEGER DEFAULT 0,
                executed_at TEXT NOT NULL,
                FOREIGN KEY (automation_id) REFERENCES automations(id) ON DELETE CASCADE
            );
            """
        )
        conn.close()

        migrated_db = DatabaseManager(legacy_db_path)
        auto_id = migrated_db.create_automation(
            name="Legacy Migrated",
            form_url="https://docs.google.com/forms/d/e/test/viewform",
            source_type="csv_upload",
            source_reference="leads.csv",
            spreadsheet_metadata={"total_valid_records": 1},
        )
        schema_id = migrated_db.save_form_schema(
            automation_id=None,
            form_url="https://docs.google.com/forms/d/e/test/viewform",
            form_title="Standalone Form",
            questions=[{"question_id": "q1", "title": "Email", "type": "short_answer"}],
            schema={"total_sections": 1, "total_questions": 1, "analysis_status": "completed"},
        )
        self.assertGreater(schema_id, 0)
        fetched = migrated_db.get_form_schema_by_url("https://docs.google.com/forms/d/e/test/viewform")
        self.assertIsNotNone(fetched)
        assert fetched is not None
        self.assertEqual(fetched["form_title"], "Standalone Form")

        migrated_db.save_field_mappings(
            automation_id=auto_id,
            mappings=[{"question_id": "q1", "column": "Email"}],
            schema_id=schema_id,
            summary={"ready_records": 1},
            validation_payload={"records": [{"source_row": 2, "status": "READY"}]},
        )
        bundle = migrated_db.get_mapping_bundle(auto_id)
        self.assertIsNotNone(bundle)
        assert bundle is not None
        self.assertEqual(bundle["summary"]["ready_records"], 1)

        sess_id = migrated_db.create_execution_session(
            automation_id=auto_id,
            form_url="https://docs.google.com/forms/d/e/test/viewform",
            total_eligible=1,
        )
        log_id = migrated_db.add_execution_log(
            automation_id=auto_id,
            session_id=sess_id,
            record_index=1,
            source_row=2,
            status="SUCCESS",
            confirmation_evidence="Recorded",
        )
        self.assertGreater(log_id, 0)


if __name__ == "__main__":
    unittest.main()
