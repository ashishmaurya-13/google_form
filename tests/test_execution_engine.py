"""Tests for sequential ExecutionEngine, duplicate protection, retries, pause/resume/stop, and DB locking."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from config.constants import ExecutionSessionStatus, SubmissionOutcome
from core.database import DatabaseManager
from core.execution_engine import ExecutionEngine
from core.field_mapper import ExecutionPayload
from core.form_filler import FillResult


class _StubBrowserManager:
    def __init__(self) -> None:
        self.headless = True
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True


class _StubFormFiller:
    """Configurable FormFiller stub driving ExecutionEngine state transitions."""

    def __init__(self, outcomes_by_row: dict[int, list[FillResult]]) -> None:
        self.outcomes_by_row = {row: list(res_list) for row, res_list in outcomes_by_row.items()}
        self.calls: list[tuple[int, bool]] = []

    def fill_and_submit(
        self,
        form_schema: Any,
        mappings: Any,
        record: dict[str, Any],
        record_index: int = 0,
        dry_run: bool = False,
        allow_local_fixture: bool = False,
        reuse_browser_context: bool = False,
    ) -> FillResult:
        row = int(record["source_row"])
        self.calls.append((row, dry_run))
        queue = self.outcomes_by_row.get(row, [])
        if queue:
            res = queue.pop(0)
            res.record_index = record_index
            res.dry_run = dry_run
            return res
        return FillResult(
            record_index=record_index,
            source_row=row,
            success=True,
            outcome=SubmissionOutcome.SUCCESS.value,
            confirmation_evidence="Recorded",
            dry_run=dry_run,
        )


class TestExecutionEngine(unittest.TestCase):
    """Verify orchestration, duplicate protection, retry rules, pause/resume/stop, and concurrency lock."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp_dir.name)
        self.db = DatabaseManager(self.base / "exec_test.db")
        self.auto_id, self.schema_id = self._seed_automation_and_payload()

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _seed_automation_and_payload(self) -> tuple[int, int]:
        form_url = "https://docs.google.com/forms/d/e/testform/viewform"
        auto_id = self.db.create_automation(
            name="Batch Test",
            form_url=form_url,
            source_type="csv_upload",
            source_reference="data/uploads/batch.csv",
            total_records=4,
            sheet_name="CSV",
            columns=["Name"],
        )
        questions = [
            {
                "question_id": "q_name",
                "title": "Full Name",
                "type": "short_answer",
                "required": True,
                "options": [],
                "section": 1,
                "validation": {},
                "locator_metadata": {"data_question_id": "q_name"},
            }
        ]
        schema_id = self.db.save_form_schema(
            automation_id=auto_id,
            form_url=form_url,
            form_title="Batch Test Form",
            questions=questions,
            schema={"form_url": form_url, "form_title": "Batch Test Form", "questions": questions},
        )
        payload = ExecutionPayload(
            automation_id=auto_id,
            form_url=form_url,
            form_schema_id=schema_id,
            spreadsheet={"source_reference": "data/uploads/batch.csv", "active_sheet": "CSV", "total_records": 4},
            mappings=[{"question_id": "q_name", "question_title": "Full Name", "column": "Name", "field_type": "short_answer", "required": True}],
            records=[
                {"source_row": 2, "status": "READY", "answers": {"q_name": "Alice"}},
                {"source_row": 3, "status": "READY", "answers": {"q_name": "Bob"}},
                {"source_row": 4, "status": "READY", "answers": {"q_name": "Cara"}},
                {"source_row": 5, "status": "INVALID", "answers": {}, "errors": ["Missing Name"]},
            ],
            summary={"ready_records": 3, "invalid_records": 1},
        )
        self.db.save_field_mappings(
            automation_id=auto_id,
            mappings=payload.mappings,
            schema_id=schema_id,
            summary=payload.summary,
            validation_payload=payload.to_dict(),
        )
        return auto_id, schema_id

    def test_real_mode_requires_explicit_confirmation(self) -> None:
        engine = ExecutionEngine(self.db, _StubBrowserManager(), _StubFormFiller({}))  # type: ignore[arg-type]
        with self.assertRaises(PermissionError):
            engine.run_batch(self.auto_id, mode="real", user_confirmed=False)

    def test_retry_confirmed_failure_never_retry_uncertain_and_duplicate_protection(self) -> None:
        # Row 2: fails once, then succeeds on retry
        # Row 3: UNCERTAIN -> must NOT be retried!
        # Row 4: succeeds immediately
        filler = _StubFormFiller(
            {
                2: [
                    FillResult(0, 2, False, SubmissionOutcome.FAILED.value, error_category="validation_failed"),
                    FillResult(0, 2, True, SubmissionOutcome.SUCCESS.value, confirmation_evidence="Recorded #2"),
                ],
                3: [
                    FillResult(0, 3, False, SubmissionOutcome.UNCERTAIN.value, error_category="submit_timeout"),
                ],
                4: [
                    FillResult(0, 4, True, SubmissionOutcome.SUCCESS.value, confirmation_evidence="Recorded #4"),
                ],
            }
        )
        bm = _StubBrowserManager()
        engine = ExecutionEngine(self.db, bm, filler)  # type: ignore[arg-type]

        summary = engine.run_batch(
            self.auto_id,
            mode="real",
            user_confirmed=True,
            delay_sec=0.0,
            max_retries=2,
        )

        self.assertEqual(summary.status, ExecutionSessionStatus.COMPLETED.value)
        self.assertEqual(summary.success_count, 2)
        self.assertEqual(summary.uncertain_count, 1)
        self.assertEqual(summary.needs_review_count, 1)  # Row 5 INVALID
        self.assertTrue(bm.stopped)
        # Row 2 called twice (1 retry), Row 3 called ONCE (never retried UNCERTAIN), Row 4 called once
        self.assertEqual([c[0] for c in filler.calls], [2, 2, 3, 4])

        # Re-run with a restarted DatabaseManager -> duplicate protection skips Rows 2 & 4, and blocks Row 3 (UNCERTAIN)
        restarted_db = DatabaseManager(self.base / "exec_test.db")
        filler2 = _StubFormFiller({})
        engine2 = ExecutionEngine(restarted_db, _StubBrowserManager(), filler2)  # type: ignore[arg-type]
        summary2 = engine2.run_batch(self.auto_id, mode="real", user_confirmed=True, delay_sec=0.0)
        self.assertEqual(filler2.calls, [])
        self.assertEqual(summary2.skipped_count, 2)
        self.assertEqual(summary2.uncertain_count, 1)

        # User reviews and marks Row 3 UNCERTAIN -> FAILED (safe to retry)
        uncertain_rows = restarted_db.get_record_submissions(self.auto_id, status="UNCERTAIN")
        self.assertEqual(len(uncertain_rows), 1)
        restarted_db.resolve_uncertain_record(uncertain_rows[0]["id"], SubmissionOutcome.FAILED.value, "Not in responses")

        filler3 = _StubFormFiller({})
        engine3 = ExecutionEngine(restarted_db, _StubBrowserManager(), filler3)  # type: ignore[arg-type]
        summary3 = engine3.run_batch(self.auto_id, mode="real", user_confirmed=True, delay_sec=0.0)
        self.assertEqual([c[0] for c in filler3.calls], [3])
        self.assertEqual(summary3.success_count, 1)

    def test_preview_mode_does_not_poison_duplicate_protection(self) -> None:
        filler = _StubFormFiller({})
        engine = ExecutionEngine(self.db, _StubBrowserManager(), filler)  # type: ignore[arg-type]

        preview_sum = engine.run_batch(self.auto_id, mode="preview", delay_sec=0.0)
        self.assertEqual(preview_sum.success_count, 3)
        self.assertTrue(all(dry is True for _, dry in filler.calls))
        # No real record_submissions stored during preview
        self.assertEqual(self.db.get_record_submissions(self.auto_id), [])

        # Real execution still processes all 3 READY rows
        filler_real = _StubFormFiller({})
        engine_real = ExecutionEngine(self.db, _StubBrowserManager(), filler_real)  # type: ignore[arg-type]
        real_sum = engine_real.run_batch(self.auto_id, mode="real", user_confirmed=True, delay_sec=0.0)
        self.assertEqual(real_sum.success_count, 3)

    def test_pause_resume_and_stop_transitions(self) -> None:
        call_counter = {"n": 0}

        def _pause_after_first() -> str | None:
            return "pause" if call_counter["n"] >= 1 else None

        class _CountingFiller(_StubFormFiller):
            def fill_and_submit(self, *args: Any, **kwargs: Any) -> FillResult:
                call_counter["n"] += 1
                return super().fill_and_submit(*args, **kwargs)

        engine = ExecutionEngine(self.db, _StubBrowserManager(), _CountingFiller({}))  # type: ignore[arg-type]
        paused = engine.run_batch(
            self.auto_id,
            mode="real",
            user_confirmed=True,
            delay_sec=0.0,
            control_checker=_pause_after_first,
        )
        self.assertEqual(paused.status, ExecutionSessionStatus.PAUSED.value)
        self.assertEqual(paused.success_count, 1)

        # Resume session -> skips Row 2, completes Rows 3 & 4
        resumed_filler = _StubFormFiller({})
        engine2 = ExecutionEngine(self.db, _StubBrowserManager(), resumed_filler)  # type: ignore[arg-type]
        resumed = engine2.run_batch(
            self.auto_id,
            mode="real",
            user_confirmed=True,
            delay_sec=0.0,
            resume_session_id=paused.session_id,
        )
        self.assertEqual(resumed.status, ExecutionSessionStatus.COMPLETED.value)
        self.assertEqual([c[0] for c in resumed_filler.calls], [3, 4])
        self.assertEqual(resumed.success_count, 3)

    def test_stop_signal_halts_execution_safely(self) -> None:
        calls = {"n": 0}

        def _stop_after_one() -> str | None:
            return "stop" if calls["n"] >= 1 else None

        class _CountingFiller(_StubFormFiller):
            def fill_and_submit(self, *args: Any, **kwargs: Any) -> FillResult:
                calls["n"] += 1
                return super().fill_and_submit(*args, **kwargs)

        engine = ExecutionEngine(self.db, _StubBrowserManager(), _CountingFiller({}))  # type: ignore[arg-type]
        stopped = engine.run_batch(
            self.auto_id,
            mode="real",
            user_confirmed=True,
            delay_sec=0.0,
            control_checker=_stop_after_one,
        )
        self.assertEqual(stopped.status, ExecutionSessionStatus.STOPPED.value)
        self.assertEqual(stopped.success_count, 1)

    def test_prevent_accidental_double_execution(self) -> None:
        self.db.create_execution_session(
            automation_id=self.auto_id,
            form_url="https://docs.google.com/forms/d/e/testform/viewform",
            status=ExecutionSessionStatus.RUNNING.value,
        )
        engine = ExecutionEngine(self.db, _StubBrowserManager(), _StubFormFiller({}))  # type: ignore[arg-type]
        with self.assertRaises(RuntimeError):
            engine.run_batch(self.auto_id, mode="real", user_confirmed=True)


if __name__ == "__main__":
    unittest.main()
