"""Sequential batch execution orchestrator with duplicate protection, retries, and pause/resume/stop."""

from __future__ import annotations

import datetime as dt
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from config.constants import (
    AutomationStatus,
    ExecutionSessionStatus,
    RecordReadinessStatus,
    SubmissionOutcome,
)
from config.settings import get_settings
from core.browser_manager import BrowserManager
from core.database import DatabaseManager
from core.field_mapper import ExecutionPayload, FieldMapping
from core.form_analyzer import FormSchema
from core.form_filler import FillResult, FormFiller
from services.logger import get_logger

logger = get_logger(__name__)

_GLOBAL_STOP_CATEGORIES = {"captcha_detected", "access_blocked", "invalid_url"}


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class ExecutionSummary:
    """Aggregated summary for a completed, paused, stopped, or failed execution session."""

    automation_id: int
    session_id: int | None = None
    mode: str = "real"
    status: str = ExecutionSessionStatus.COMPLETED.value
    total_records: int = 0
    attempted_count: int = 0
    success_count: int = 0
    failed_count: int = 0
    uncertain_count: int = 0
    skipped_count: int = 0
    needs_review_count: int = 0
    error_message: str = ""
    results: list[FillResult] = field(default_factory=list)


class ExecutionEngine:
    """Coordinates sequential Google Form submissions with persistent state and safety gates."""

    def __init__(
        self,
        db: DatabaseManager | None = None,
        browser_manager: BrowserManager | None = None,
        form_filler: FormFiller | None = None,
    ) -> None:
        self.db = db or DatabaseManager()
        self.browser_manager = browser_manager or BrowserManager()
        self.form_filler = form_filler or FormFiller(self.browser_manager)

    def run_batch(
        self,
        automation_id: int,
        records: list[dict[str, Any]] | ExecutionPayload | None = None,
        on_progress: Callable[[int, int, FillResult], None] | None = None,
        mode: str = "real",
        user_confirmed: bool = False,
        delay_sec: float | None = None,
        max_retries: int | None = None,
        headless: bool | None = None,
        resume_session_id: int | None = None,
        allow_local_fixture: bool = False,
        control_checker: Callable[[], str | None] | None = None,
    ) -> ExecutionSummary:
        """Execute sequential form submissions for READY records in `ExecutionPayload`.

        `mode`: `'real'` (submits forms; requires `user_confirmed=True`) or `'preview'`
        (fills & verifies without clicking Submit).
        """
        if mode not in {"real", "preview"}:
            raise ValueError(f"Unsupported execution mode: {mode}")

        if mode == "real" and not user_confirmed:
            raise PermissionError(
                "Real Google Form submission requires explicit user confirmation (user_confirmed=True)."
            )

        settings = get_settings()
        effective_delay = settings.submission_delay_sec if delay_sec is None else max(0.0, float(delay_sec))
        effective_retries = settings.max_retries if max_retries is None else max(0, int(max_retries))
        if headless is not None:
            self.browser_manager.headless = bool(headless)

        # Load persisted payload & schema from SQLite if not supplied directly
        payload = self._resolve_payload(automation_id=automation_id, records=records)
        form_schema = self._resolve_form_schema(automation_id=automation_id, payload=payload)
        mappings = [FieldMapping.from_dict(m) for m in payload.mappings]

        source_ref = str(payload.spreadsheet.get("source_reference", ""))
        sheet_name = str(payload.spreadsheet.get("active_sheet", ""))

        # Partition records by Prompt 3 readiness status
        all_records = list(payload.records)
        eligible_records = [
            r for r in all_records if str(r.get("status", "")) == RecordReadinessStatus.READY.value
        ]
        ineligible_review = sum(
            1
            for r in all_records
            if str(r.get("status", "")) in {RecordReadinessStatus.NEEDS_REVIEW.value, RecordReadinessStatus.INVALID.value}
        )
        ineligible_skipped = sum(
            1 for r in all_records if str(r.get("status", "")) == RecordReadinessStatus.SKIPPED.value
        )

        # Create or resume persistent execution session (blocks concurrent double execution)
        session_id = self._start_or_resume_session(
            automation_id=automation_id,
            form_url=form_schema.form_url,
            source_reference=source_ref,
            sheet_name=sheet_name,
            mode=mode,
            total_eligible=len(eligible_records),
            config={
                "delay_sec": effective_delay,
                "max_retries": effective_retries,
                "headless": self.browser_manager.headless,
                "mode": mode,
            },
            resume_session_id=resume_session_id,
            initial_needs_review=ineligible_review,
            initial_skipped=ineligible_skipped,
        )

        if mode == "real":
            self.db.update_automation(automation_id, status=AutomationStatus.RUNNING.value)

        summary = ExecutionSummary(
            automation_id=automation_id,
            session_id=session_id,
            mode=mode,
            status=ExecutionSessionStatus.RUNNING.value,
            total_records=len(all_records),
            skipped_count=ineligible_skipped,
            needs_review_count=ineligible_review,
        )

        # Seed resumed counters if resuming an existing paused session
        if resume_session_id is not None:
            existing_sess = self.db.get_execution_session(session_id)
            if existing_sess:
                summary.attempted_count = int(existing_sess.get("attempted_count", 0))
                summary.success_count = int(existing_sess.get("success_count", 0))
                summary.failed_count = int(existing_sess.get("failed_count", 0))
                summary.uncertain_count = int(existing_sess.get("uncertain_count", 0))
                summary.skipped_count = int(existing_sess.get("skipped_count", ineligible_skipped))
                summary.needs_review_count = int(existing_sess.get("needs_review_count", ineligible_review))

        logger.info(
            "Execution session #%d started for automation #%d (mode=%s, eligible=%d).",
            session_id,
            automation_id,
            mode,
            len(eligible_records),
        )

        try:
            self.browser_manager.start()

            for idx, rec in enumerate(eligible_records, start=1):
                # 1. Check pause/stop flags before starting each record
                signal = self._check_control_signal(session_id, control_checker)
                if signal in {"pause", "stop"}:
                    final_status = (
                        ExecutionSessionStatus.PAUSED.value
                        if signal == "pause"
                        else ExecutionSessionStatus.STOPPED.value
                    )
                    summary.status = final_status
                    self.db.update_execution_session(
                        session_id,
                        status=final_status,
                        completed_at=_utc_now_iso() if signal == "stop" else None,
                    )
                    if mode == "real":
                        self.db.update_automation(
                            automation_id,
                            status=AutomationStatus.PAUSED.value
                            if signal == "pause"
                            else AutomationStatus.READY.value,
                        )
                    logger.info("Execution session #%d %s cleanly at record %d.", session_id, final_status, idx)
                    return summary

                source_row = int(rec.get("source_row", idx + 1))
                answers = dict(rec.get("answers") or {})
                fingerprint = self.db.compute_record_fingerprint(
                    automation_id=automation_id,
                    form_url=form_schema.form_url,
                    source_reference=source_ref,
                    sheet_name=sheet_name,
                    source_row=source_row,
                    answers=answers,
                )

                self.db.update_execution_session(
                    session_id,
                    current_record_index=idx,
                    current_source_row=source_row,
                )

                # 2. Persistent duplicate protection & UNCERTAIN guard (real mode only)
                if mode == "real":
                    protected, reason, existing = self.db.is_record_protected(
                        automation_id=automation_id,
                        record_fingerprint=fingerprint,
                    )
                    if protected:
                        if reason == "duplicate_success":
                            summary.skipped_count += 1
                            skip_res = FillResult(
                                record_index=idx,
                                source_row=source_row,
                                success=False,
                                outcome=SubmissionOutcome.SKIPPED.value,
                                error_category="duplicate_protected",
                                error_message=f"Row {source_row} already submitted successfully; skipped duplicate.",
                            )
                        else:
                            summary.uncertain_count += 1
                            skip_res = FillResult(
                                record_index=idx,
                                source_row=source_row,
                                success=False,
                                outcome=SubmissionOutcome.UNCERTAIN.value,
                                error_category="unresolved_uncertain",
                                error_message=(
                                    f"Row {source_row} has an unresolved UNCERTAIN submission; "
                                    "skipping automatic retry."
                                ),
                            )
                        summary.results.append(skip_res)
                        self.db.add_execution_log(
                            automation_id=automation_id,
                            session_id=session_id,
                            record_index=idx,
                            source_row=source_row,
                            record_summary=f"Row {source_row}",
                            status=skip_res.outcome,
                            error_category=skip_res.error_category,
                            error_message=skip_res.error_message,
                        )
                        self._sync_session_totals(session_id, summary)
                        if on_progress is not None:
                            on_progress(idx, len(eligible_records), skip_res)
                        continue

                # 3. Execute filling + submission with safe retry policy
                rec_started_iso = _utc_now_iso()
                result, retry_count = self._execute_with_retries(
                    form_schema=form_schema,
                    mappings=mappings,
                    record=rec,
                    record_index=idx,
                    max_retries=effective_retries,
                    dry_run=(mode == "preview"),
                    allow_local_fixture=allow_local_fixture,
                )
                rec_completed_iso = _utc_now_iso()

                summary.attempted_count += 1
                summary.results.append(result)

                if result.outcome == SubmissionOutcome.SUCCESS.value:
                    summary.success_count += 1
                elif result.outcome == SubmissionOutcome.UNCERTAIN.value:
                    summary.uncertain_count += 1
                elif result.outcome == SubmissionOutcome.NEEDS_REVIEW.value:
                    summary.needs_review_count += 1
                elif result.outcome == SubmissionOutcome.SKIPPED.value:
                    summary.skipped_count += 1
                else:
                    summary.failed_count += 1

                # 4. Persist state immediately after every record
                if mode == "real":
                    self.db.upsert_record_submission(
                        automation_id=automation_id,
                        session_id=session_id,
                        record_fingerprint=fingerprint,
                        source_row=source_row,
                        record_index=idx,
                        status=result.outcome,
                        retry_count=retry_count,
                        error_category=result.error_category,
                        error_message=result.error_message,
                        confirmation_evidence=result.confirmation_evidence,
                        screenshot_path=result.screenshot_path,
                        started_at=rec_started_iso,
                        completed_at=rec_completed_iso,
                        duration_ms=result.duration_ms,
                    )
                    self._sync_automation_submission_counts(automation_id)

                self.db.add_execution_log(
                    automation_id=automation_id,
                    session_id=session_id,
                    record_index=idx,
                    source_row=source_row,
                    record_summary=f"Row {source_row} ({mode})",
                    status=result.outcome,
                    retry_count=retry_count,
                    error_category=result.error_category,
                    error_message=result.error_message,
                    confirmation_evidence=result.confirmation_evidence,
                    screenshot_path=result.screenshot_path,
                    duration_ms=result.duration_ms,
                )
                self._sync_session_totals(session_id, summary)

                if on_progress is not None:
                    on_progress(idx, len(eligible_records), result)

                # Stop entire batch safely on global security/access blocks
                if result.error_category in _GLOBAL_STOP_CATEGORIES:
                    summary.status = ExecutionSessionStatus.STOPPED.value
                    summary.error_message = result.error_message
                    self.db.update_execution_session(
                        session_id,
                        status=ExecutionSessionStatus.STOPPED.value,
                        error_summary=result.error_message,
                        completed_at=_utc_now_iso(),
                    )
                    if mode == "real":
                        self.db.update_automation(automation_id, status=AutomationStatus.FAILED.value)
                    logger.warning(
                        "Execution session #%d halted due to global gate (%s).",
                        session_id,
                        result.error_category,
                    )
                    return summary

                # 5. Controlled delay between submissions
                if idx < len(eligible_records) and effective_delay > 0:
                    interrupted = self._sleep_with_control_check(
                        delay_sec=effective_delay,
                        session_id=session_id,
                        control_checker=control_checker,
                    )
                    if interrupted in {"pause", "stop"}:
                        final_status = (
                            ExecutionSessionStatus.PAUSED.value
                            if interrupted == "pause"
                            else ExecutionSessionStatus.STOPPED.value
                        )
                        summary.status = final_status
                        self.db.update_execution_session(
                            session_id,
                            status=final_status,
                            completed_at=_utc_now_iso() if interrupted == "stop" else None,
                        )
                        if mode == "real":
                            self.db.update_automation(
                                automation_id,
                                status=AutomationStatus.PAUSED.value
                                if interrupted == "pause"
                                else AutomationStatus.READY.value,
                            )
                        return summary

            # Finished all eligible records
            summary.status = ExecutionSessionStatus.COMPLETED.value
            self.db.update_execution_session(
                session_id,
                status=ExecutionSessionStatus.COMPLETED.value,
                completed_at=_utc_now_iso(),
            )
            if mode == "real":
                final_auto_status = (
                    AutomationStatus.COMPLETED.value
                    if summary.failed_count == 0 and summary.uncertain_count == 0
                    else AutomationStatus.READY.value
                )
                self.db.update_automation(
                    automation_id,
                    status=final_auto_status,
                    completed_at=_utc_now_iso()
                    if final_auto_status == AutomationStatus.COMPLETED.value
                    else None,
                )
            return summary

        except Exception as exc:
            logger.exception("Execution session #%d crashed unexpectedly.", session_id)
            summary.status = ExecutionSessionStatus.FAILED.value
            summary.error_message = str(exc)
            self.db.update_execution_session(
                session_id,
                status=ExecutionSessionStatus.FAILED.value,
                error_summary=str(exc),
                completed_at=_utc_now_iso(),
            )
            if mode == "real":
                self.db.update_automation(automation_id, status=AutomationStatus.FAILED.value)
            return summary
        finally:
            self.browser_manager.stop()

    def _execute_with_retries(
        self,
        form_schema: FormSchema,
        mappings: list[FieldMapping],
        record: dict[str, Any],
        record_index: int,
        max_retries: int,
        dry_run: bool,
        allow_local_fixture: bool,
    ) -> tuple[FillResult, int]:
        """Execute a single record, retrying ONLY confirmed non-global failures."""
        attempts_used = 0
        last_result: FillResult | None = None

        for attempt in range(max_retries + 1):
            attempts_used = attempt
            res = self.form_filler.fill_and_submit(
                form_schema=form_schema,
                mappings=mappings,
                record=record,
                record_index=record_index,
                dry_run=dry_run,
                allow_local_fixture=allow_local_fixture,
                reuse_browser_context=True,
            )
            last_result = res

            # Never retry SUCCESS, UNCERTAIN, NEEDS_REVIEW, SKIPPED, or global access blocks
            if res.outcome != SubmissionOutcome.FAILED.value:
                return res, attempts_used
            if res.error_category in _GLOBAL_STOP_CATEGORIES:
                return res, attempts_used

            if attempt < max_retries:
                logger.info(
                    "Retrying row %d (attempt %d/%d) after confirmed failure: %s",
                    res.source_row,
                    attempt + 1,
                    max_retries,
                    res.error_category,
                )
                time.sleep(0.4)

        assert last_result is not None
        return last_result, attempts_used

    def _resolve_payload(
        self,
        automation_id: int,
        records: list[dict[str, Any]] | ExecutionPayload | None,
    ) -> ExecutionPayload:
        if isinstance(records, ExecutionPayload):
            return records
        bundle = self.db.get_mapping_bundle(automation_id)
        if not bundle or not bundle.get("validation_payload"):
            raise ValueError(
                f"No validated ExecutionPayload found for automation #{automation_id}. "
                "Save and validate mappings in Data Mapping first."
            )
        payload = ExecutionPayload.from_dict(bundle["validation_payload"])
        if isinstance(records, list):
            payload.records = records
        return payload

    def _resolve_form_schema(
        self,
        automation_id: int,
        payload: ExecutionPayload,
    ) -> FormSchema:
        schema_row = self.db.get_form_schema(automation_id)
        if schema_row is None and payload.form_url:
            schema_row = self.db.get_form_schema_by_url(payload.form_url)
        if schema_row is None:
            raise ValueError(f"No inspected FormSchema found for automation #{automation_id}.")

        schema_dict = dict(schema_row.get("schema") or {})
        if not schema_dict.get("questions") and schema_row.get("questions"):
            schema_dict["questions"] = schema_row["questions"]
        schema_dict.setdefault("form_url", schema_row.get("form_url", payload.form_url))
        schema_dict.setdefault("form_title", schema_row.get("form_title", ""))
        return FormSchema.from_dict(schema_dict)

    def _start_or_resume_session(
        self,
        automation_id: int,
        form_url: str,
        source_reference: str,
        sheet_name: str,
        mode: str,
        total_eligible: int,
        config: dict[str, Any],
        resume_session_id: int | None,
        initial_needs_review: int,
        initial_skipped: int,
    ) -> int:
        if resume_session_id is not None:
            existing = self.db.get_execution_session(resume_session_id)
            if existing is None:
                raise ValueError(f"Execution session #{resume_session_id} not found.")
            if existing["status"] == ExecutionSessionStatus.RUNNING.value:
                raise RuntimeError(f"Execution session #{resume_session_id} is already running.")
            self.db.clear_session_control_flags(resume_session_id)
            self.db.update_execution_session(
                resume_session_id,
                status=ExecutionSessionStatus.RUNNING.value,
                total_eligible=total_eligible,
            )
            return resume_session_id

        session_id = self.db.create_execution_session(
            automation_id=automation_id,
            form_url=form_url,
            source_reference=source_reference,
            sheet_name=sheet_name,
            mode=mode,
            total_eligible=total_eligible,
            config=config,
            status=ExecutionSessionStatus.RUNNING.value,
        )
        self.db.update_execution_session(
            session_id,
            needs_review_count=initial_needs_review,
            skipped_count=initial_skipped,
        )
        return session_id

    def _check_control_signal(
        self,
        session_id: int,
        control_checker: Callable[[], str | None] | None,
    ) -> str | None:
        if control_checker is not None:
            sig = control_checker()
            if sig in {"pause", "stop"}:
                return sig
        sess = self.db.get_execution_session(session_id)
        if not sess:
            return "stop"
        if sess.get("stop_requested"):
            return "stop"
        if sess.get("pause_requested"):
            return "pause"
        return None

    def _sleep_with_control_check(
        self,
        delay_sec: float,
        session_id: int,
        control_checker: Callable[[], str | None] | None,
    ) -> str | None:
        deadline = time.monotonic() + delay_sec
        while time.monotonic() < deadline:
            sig = self._check_control_signal(session_id, control_checker)
            if sig in {"pause", "stop"}:
                return sig
            time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
        return None

    def _sync_session_totals(self, session_id: int, summary: ExecutionSummary) -> None:
        self.db.update_execution_session(
            session_id,
            attempted_count=summary.attempted_count,
            success_count=summary.success_count,
            failed_count=summary.failed_count,
            uncertain_count=summary.uncertain_count,
            skipped_count=summary.skipped_count,
            needs_review_count=summary.needs_review_count,
        )

    def _sync_automation_submission_counts(self, automation_id: int) -> None:
        records = self.db.get_record_submissions(automation_id)
        success = sum(1 for r in records if r["status"] == SubmissionOutcome.SUCCESS.value)
        failed = sum(1 for r in records if r["status"] == SubmissionOutcome.FAILED.value)
        self.db.update_automation(
            automation_id,
            success_count=success,
            failed_count=failed,
        )
