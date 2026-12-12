"""Production Playwright Google Form filling, multi-section navigation, and submission verification."""

from __future__ import annotations

import datetime as dt
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from config.constants import SubmissionOutcome
from core.browser_manager import BrowserManager
from core.field_mapper import FieldMapping, RecordValidationResult
from core.form_analyzer import FormQuestion, FormSchema
from services.logger import get_logger
from services.validation import validate_google_form_url

logger = get_logger(__name__)

_CONFIRMATION_PATTERNS: tuple[str, ...] = (
    r"your response has been recorded",
    r"submit another response",
    r"thank you for your response",
    r"your answer has been recorded",
)


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _norm_text(value: str) -> str:
    """Normalize labels/options for punctuation, case, and whitespace comparison."""
    cleaned = re.sub(r"[^a-zA-Z0-9]+", " ", (value or "").strip().lower())
    return " ".join(cleaned.split())


@dataclass
class FillResult:
    """Outcome of filling and verifying/submitting a single spreadsheet record."""

    record_index: int
    source_row: int = 0
    success: bool = False
    outcome: str = SubmissionOutcome.FAILED.value
    duration_ms: int = 0
    error_category: str = ""
    error_message: str = ""
    confirmation_evidence: str = ""
    screenshot_path: str = ""
    filled_questions: list[str] = field(default_factory=list)
    submitted_at: str = ""
    dry_run: bool = False


class FormFiller:
    """Fills and verifies Google Forms via Playwright `BrowserManager`."""

    def __init__(
        self,
        browser_manager: BrowserManager | None = None,
        max_sections: int = 20,
        allow_file_upload: bool = False,
    ) -> None:
        self.browser_manager = browser_manager or BrowserManager()
        self.max_sections = max_sections
        self.allow_file_upload = allow_file_upload

    def fill_and_submit(
        self,
        form_schema: FormSchema,
        mappings: list[FieldMapping],
        record: dict[str, Any] | RecordValidationResult,
        record_index: int = 0,
        dry_run: bool = False,
        allow_local_fixture: bool = False,
        reuse_browser_context: bool = False,
    ) -> FillResult:
        """Populate, validate, and (unless `dry_run=True`) submit a single record."""
        started = time.perf_counter()

        if isinstance(record, RecordValidationResult):
            source_row = record.source_row
            answers = dict(record.answers)
            record_status = record.status
        else:
            source_row = int(record.get("source_row", record_index + 1))
            answers = dict(record.get("answers") if "answers" in record else record)
            record_status = str(record.get("status", "READY"))

        # Pre-flight eligibility gate
        if record_status not in {"READY", "NEEDS_REVIEW"}:
            return FillResult(
                record_index=record_index,
                source_row=source_row,
                success=False,
                outcome=SubmissionOutcome.NEEDS_REVIEW.value
                if record_status == "INVALID"
                else SubmissionOutcome.SKIPPED.value,
                duration_ms=int((time.perf_counter() - started) * 1000),
                error_category="ineligible_record",
                error_message=f"Record row {source_row} has status '{record_status}' and cannot be auto-submitted.",
                dry_run=dry_run,
            )

        target_url = self._validate_url(form_schema.form_url, allow_local_fixture=allow_local_fixture)
        if target_url is None:
            return FillResult(
                record_index=record_index,
                source_row=source_row,
                success=False,
                outcome=SubmissionOutcome.FAILED.value,
                duration_ms=int((time.perf_counter() - started) * 1000),
                error_category="invalid_url",
                error_message="Form URL failed validation; refusing navigation.",
                dry_run=dry_run,
            )

        page = None
        try:
            if not reuse_browser_context or self.browser_manager._context is None:
                self.browser_manager.start()
            page = self.browser_manager.new_page()

            nav = self.browser_manager.navigate_safely(page, target_url)
            if not nav.success:
                shot = self.browser_manager.capture_screenshot(page, prefix=f"nav_row_{source_row}")
                return FillResult(
                    record_index=record_index,
                    source_row=source_row,
                    success=False,
                    outcome=SubmissionOutcome.FAILED.value,
                    duration_ms=int((time.perf_counter() - started) * 1000),
                    error_category="navigation_error",
                    error_message=nav.error_message or "Failed to load form URL.",
                    screenshot_path=str(shot) if shot else "",
                    dry_run=dry_run,
                )

            result = self._execute_page_flow(
                page=page,
                form_schema=form_schema,
                mappings=mappings,
                answers=answers,
                record_index=record_index,
                source_row=source_row,
                dry_run=dry_run,
            )
            result.duration_ms = int((time.perf_counter() - started) * 1000)
            return result
        except Exception as exc:
            logger.warning("Browser execution error on row %d: %s", source_row, exc)
            shot = self.browser_manager.capture_screenshot(page, prefix=f"err_row_{source_row}")
            return FillResult(
                record_index=record_index,
                source_row=source_row,
                success=False,
                outcome=SubmissionOutcome.FAILED.value,
                duration_ms=int((time.perf_counter() - started) * 1000),
                error_category="browser_error",
                error_message=f"Browser automation failed: {exc}",
                screenshot_path=str(shot) if shot else "",
                dry_run=dry_run,
            )
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass
            if not reuse_browser_context:
                self.browser_manager.stop()

    def _execute_page_flow(
        self,
        page: Any,
        form_schema: FormSchema,
        mappings: list[FieldMapping],
        answers: dict[str, Any],
        record_index: int,
        source_row: int,
        dry_run: bool,
    ) -> FillResult:
        """Traverse sections, fill verified questions, validate, and submit/preview."""
        q_by_id = {q.question_id: q for q in form_schema.questions}
        m_by_qid = {m.question_id: m for m in mappings}
        filled_qids: list[str] = []

        for section_num in range(1, self.max_sections + 1):
            gate_outcome = self._check_access_gates(page, source_row=source_row)
            if gate_outcome is not None:
                gate_outcome.record_index = record_index
                gate_outcome.dry_run = dry_run
                return gate_outcome

            visible_items = self._discover_visible_question_blocks(page)
            if not visible_items:
                shot = self.browser_manager.capture_screenshot(page, prefix=f"empty_sec_row_{source_row}")
                return FillResult(
                    record_index=record_index,
                    source_row=source_row,
                    success=False,
                    outcome=SubmissionOutcome.FAILED.value,
                    error_category="locator_missing",
                    error_message=f"No question containers found on section {section_num}.",
                    screenshot_path=str(shot) if shot else "",
                    dry_run=dry_run,
                )

            # Match visible containers against FormSchema questions
            for block in visible_items:
                matched_q = self._match_block_to_question(block, form_schema.questions)
                if matched_q is None:
                    # Unknown/unexpected required question on path
                    if block.get("required"):
                        shot = self.browser_manager.capture_screenshot(page, prefix=f"unmapped_req_{source_row}")
                        return FillResult(
                            record_index=record_index,
                            source_row=source_row,
                            success=False,
                            outcome=SubmissionOutcome.NEEDS_REVIEW.value,
                            error_category="validation_failed",
                            error_message=(
                                f"Encountered unmapped required question '{block.get('title', 'Unknown')}' "
                                f"on section {section_num}; stopping safely."
                            ),
                            screenshot_path=str(shot) if shot else "",
                            filled_questions=filled_qids,
                            dry_run=dry_run,
                        )
                    continue

                qid = matched_q.question_id
                mapping = m_by_qid.get(qid)
                has_answer = qid in answers and answers[qid] not in ("", None, [])

                if not has_answer:
                    if matched_q.required:
                        shot = self.browser_manager.capture_screenshot(page, prefix=f"missing_req_{source_row}")
                        return FillResult(
                            record_index=record_index,
                            source_row=source_row,
                            success=False,
                            outcome=SubmissionOutcome.NEEDS_REVIEW.value,
                            error_category="validation_failed",
                            error_message=(
                                f"Required question '{matched_q.title}' has no mapped/provided value."
                            ),
                            screenshot_path=str(shot) if shot else "",
                            filled_questions=filled_qids,
                            dry_run=dry_run,
                        )
                    continue

                if mapping and not mapping.source_column and mapping.status == "SKIPPED_OPTIONAL":
                    continue

                err_cat, err_msg = self._fill_and_verify_question(
                    page=page,
                    question=matched_q,
                    block_index=int(block["dom_index"]),
                    value=answers[qid],
                )
                if err_cat:
                    outcome = (
                        SubmissionOutcome.NEEDS_REVIEW.value
                        if err_cat == "unsupported_field"
                        else SubmissionOutcome.FAILED.value
                    )
                    shot = self.browser_manager.capture_screenshot(page, prefix=f"fill_err_{source_row}")
                    return FillResult(
                        record_index=record_index,
                        source_row=source_row,
                        success=False,
                        outcome=outcome,
                        error_category=err_cat,
                        error_message=err_msg,
                        screenshot_path=str(shot) if shot else "",
                        filled_questions=filled_qids,
                        dry_run=dry_run,
                    )
                filled_qids.append(qid)

            # Section validation before navigating
            if self._has_inline_validation_error(page):
                shot = self.browser_manager.capture_screenshot(page, prefix=f"sec_val_{source_row}")
                return FillResult(
                    record_index=record_index,
                    source_row=source_row,
                    success=False,
                    outcome=SubmissionOutcome.FAILED.value,
                    error_category="validation_failed",
                    error_message=f"Form reported validation errors on section {section_num}.",
                    screenshot_path=str(shot) if shot else "",
                    filled_questions=filled_qids,
                    dry_run=dry_run,
                )

            next_btn = self._find_nav_button(page, "Next")
            submit_btn = self._find_nav_button(page, "Submit")

            if next_btn is not None:
                prev_sig = self._section_signature(visible_items)
                next_btn.click(timeout=8000)
                page.wait_for_timeout(450)
                after_items = self._discover_visible_question_blocks(page)
                after_sig = self._section_signature(after_items)
                if self._has_inline_validation_error(page) or (after_sig == prev_sig and submit_btn is None):
                    shot = self.browser_manager.capture_screenshot(page, prefix=f"next_blocked_{source_row}")
                    return FillResult(
                        record_index=record_index,
                        source_row=source_row,
                        success=False,
                        outcome=SubmissionOutcome.FAILED.value,
                        error_category="validation_failed",
                        error_message=(
                            f"Could not advance past section {section_num}: form validation blocked transition."
                        ),
                        screenshot_path=str(shot) if shot else "",
                        filled_questions=filled_qids,
                        dry_run=dry_run,
                    )
                continue

            if submit_btn is not None:
                return self._verify_and_submit(
                    page=page,
                    submit_btn=submit_btn,
                    form_schema=form_schema,
                    answers=answers,
                    filled_qids=filled_qids,
                    record_index=record_index,
                    source_row=source_row,
                    dry_run=dry_run,
                )

            shot = self.browser_manager.capture_screenshot(page, prefix=f"no_submit_{source_row}")
            return FillResult(
                record_index=record_index,
                source_row=source_row,
                success=False,
                outcome=SubmissionOutcome.FAILED.value,
                error_category="navigation_error",
                error_message=f"Neither Next nor Submit control found on section {section_num}.",
                screenshot_path=str(shot) if shot else "",
                filled_questions=filled_qids,
                dry_run=dry_run,
            )

        return FillResult(
            record_index=record_index,
            source_row=source_row,
            success=False,
            outcome=SubmissionOutcome.FAILED.value,
            error_category="navigation_error",
            error_message="Exceeded maximum section traversal depth.",
            filled_questions=filled_qids,
            dry_run=dry_run,
        )

    def _verify_and_submit(
        self,
        page: Any,
        submit_btn: Any,
        form_schema: FormSchema,
        answers: dict[str, Any],
        filled_qids: list[str],
        record_index: int,
        source_row: int,
        dry_run: bool,
    ) -> FillResult:
        """Run 5-point pre-submission check, click Submit (if not dry_run), and verify confirmation."""
        # Pre-submission checks 1-5:
        missing_mapped_required = [
            q.title
            for q in form_schema.questions
            if q.required and q.question_id in answers and q.question_id not in filled_qids
        ]
        if missing_mapped_required:
            return FillResult(
                record_index=record_index,
                source_row=source_row,
                success=False,
                outcome=SubmissionOutcome.NEEDS_REVIEW.value,
                error_category="validation_failed",
                error_message=(
                    "Pre-submission verification failed: required question(s) were not filled "
                    f"({', '.join(missing_mapped_required)})."
                ),
                filled_questions=filled_qids,
                dry_run=dry_run,
            )

        if self._has_inline_validation_error(page):
            return FillResult(
                record_index=record_index,
                source_row=source_row,
                success=False,
                outcome=SubmissionOutcome.FAILED.value,
                error_category="validation_failed",
                error_message="Pre-submission verification detected form validation errors.",
                filled_questions=filled_qids,
                dry_run=dry_run,
            )

        if dry_run:
            return FillResult(
                record_index=record_index,
                source_row=source_row,
                success=True,
                outcome=SubmissionOutcome.SUCCESS.value,
                confirmation_evidence=(
                    f"Preview mode verified {len(filled_qids)} filled question(s); Submit NOT clicked."
                ),
                filled_questions=filled_qids,
                submitted_at=_utc_now_iso(),
                dry_run=True,
            )

        # Click Submit and observe confirmation outcome
        try:
            submit_btn.click(timeout=8000)
        except Exception as exc:
            shot = self.browser_manager.capture_screenshot(page, prefix=f"submit_click_{source_row}")
            return FillResult(
                record_index=record_index,
                source_row=source_row,
                success=False,
                outcome=SubmissionOutcome.UNCERTAIN.value,
                error_category="submit_timeout",
                error_message=(
                    f"Error or timeout while clicking Submit ({exc}); submission state is uncertain. "
                    "Do not blindly resubmit without checking Google Form responses."
                ),
                screenshot_path=str(shot) if shot else "",
                filled_questions=filled_qids,
                dry_run=False,
            )

        return self._verify_submission_outcome(
            page=page,
            filled_qids=filled_qids,
            record_index=record_index,
            source_row=source_row,
        )

    def _verify_submission_outcome(
        self,
        page: Any,
        filled_qids: list[str],
        record_index: int,
        source_row: int,
    ) -> FillResult:
        """Inspect post-Submit page state and classify as SUCCESS, FAILED, or UNCERTAIN."""
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            state = self._read_post_submit_state(page)
            url_lower = str(state.get("url", "")).lower()
            body_text = str(state.get("body_text", ""))
            body_lower = body_text.lower()
            has_alert = bool(state.get("has_alert"))
            has_submit = bool(state.get("has_submit"))
            has_confirm_el = bool(state.get("has_confirm_marker"))

            matched_phrase = next(
                (pat for pat in _CONFIRMATION_PATTERNS if re.search(pat, body_lower)),
                None,
            )
            if "/formresponse" in url_lower or has_confirm_el or (matched_phrase and not has_submit):
                evidence = (
                    f"Confirmation detected (url={state.get('url', '')}"
                    f"{f', text={matched_phrase}' if matched_phrase else ''})"
                )
                return FillResult(
                    record_index=record_index,
                    source_row=source_row,
                    success=True,
                    outcome=SubmissionOutcome.SUCCESS.value,
                    confirmation_evidence=evidence,
                    filled_questions=filled_qids,
                    submitted_at=_utc_now_iso(),
                    dry_run=False,
                )

            if has_alert and has_submit:
                shot = self.browser_manager.capture_screenshot(page, prefix=f"submit_val_{source_row}")
                return FillResult(
                    record_index=record_index,
                    source_row=source_row,
                    success=False,
                    outcome=SubmissionOutcome.FAILED.value,
                    error_category="validation_failed",
                    error_message="Form remained on page with validation errors after clicking Submit.",
                    screenshot_path=str(shot) if shot else "",
                    filled_questions=filled_qids,
                    dry_run=False,
                )

            page.wait_for_timeout(300)

        # Timed out waiting for observable confirmation -> UNCERTAIN (never blindly retry!)
        shot = self.browser_manager.capture_screenshot(page, prefix=f"submit_uncertain_{source_row}")
        return FillResult(
            record_index=record_index,
            source_row=source_row,
            success=False,
            outcome=SubmissionOutcome.UNCERTAIN.value,
            error_category="submit_timeout",
            error_message=(
                "Timed out waiting for Google Forms confirmation page after clicking Submit. "
                "Submission may have reached Google; marked UNCERTAIN to prevent duplicates."
            ),
            screenshot_path=str(shot) if shot else "",
            filled_questions=filled_qids,
            dry_run=False,
        )

    @staticmethod
    def _read_post_submit_state(page: Any) -> dict[str, Any]:
        return page.evaluate(
            """() => {
                const clean = (t) => (t || "").replace(/\\s+/g, " ").trim();
                const body = clean(document.body ? document.body.innerText : "");
                const submitBtn = [...document.querySelectorAll('div[role="button"], button, input[type="submit"]')]
                    .some((b) => /^submit$/i.test(clean(b.innerText || b.value || b.getAttribute("aria-label"))));
                const hasAlert = Boolean(document.querySelector('[role="alert"]'));
                const hasConfirmMarker = Boolean(
                    document.querySelector('[data-confirmation-page], .freebirdFormviewerViewResponseConfirmationMessage')
                );
                return {
                    url: window.location.href || "",
                    body_text: body,
                    has_submit: submitBtn,
                    has_alert: hasAlert,
                    has_confirm_marker: hasConfirmMarker,
                };
            }"""
        )

    # ------------------------------------------------------------------
    # Question Filling Handlers (13 Supported Question Types)
    # ------------------------------------------------------------------
    def _fill_and_verify_question(
        self,
        page: Any,
        question: FormQuestion,
        block_index: int,
        value: Any,
    ) -> tuple[str, str]:
        """Fill a single question block and verify the resulting state."""
        container = page.locator(
            'div[role="listitem"], [data-question-id], fieldset.question-item, .question-item'
        ).nth(block_index)

        ftype = question.field_type
        if ftype in {"short_answer", "paragraph"}:
            return self._fill_text_question(container, question, str(value))

        if ftype == "multiple_choice":
            return self._fill_multiple_choice(container, question, str(value))

        if ftype == "checkboxes":
            items = value if isinstance(value, list) else [x.strip() for x in str(value).split(",") if x.strip()]
            return self._fill_checkboxes(container, question, [str(i) for i in items])

        if ftype == "dropdown":
            return self._fill_dropdown(page, container, question, str(value))

        if ftype == "date":
            return self._fill_date(container, question, str(value))

        if ftype == "time":
            return self._fill_time(page, container, question, str(value))

        if ftype in {"linear_scale", "rating"}:
            return self._fill_scale_or_rating(container, question, str(value))

        if ftype == "multiple_choice_grid":
            if not isinstance(value, dict):
                return "validation_failed", f"'{question.title}': expected dict for multiple_choice_grid."
            return self._fill_mc_grid(container, question, value)

        if ftype == "checkbox_grid":
            if not isinstance(value, dict):
                return "validation_failed", f"'{question.title}': expected dict for checkbox_grid."
            return self._fill_cb_grid(container, question, value)

        if ftype == "file_upload":
            return self._handle_file_upload(container, question, str(value))

        return (
            "unsupported_field",
            f"Question '{question.title}' has type '{ftype}' requiring manual review.",
        )

    @staticmethod
    def _fill_text_question(container: Any, question: FormQuestion, text_val: str) -> tuple[str, str]:
        selector = (
            'textarea, [role="textbox"][aria-multiline="true"]'
            if question.field_type == "paragraph"
            else 'input:not([type="hidden"]):not([type="radio"]):not([type="checkbox"]):not([type="file"]), [role="textbox"]'
        )
        field_loc = container.locator(selector).first
        if field_loc.count() == 0:
            return "locator_missing", f"Could not locate text input for '{question.title}'."

        field_loc.fill(text_val)
        try:
            observed = field_loc.input_value()
        except Exception:
            observed = field_loc.inner_text()

        if observed != text_val:
            return (
                "validation_failed",
                f"Post-fill verification mismatch on '{question.title}'.",
            )
        return "", ""

    @staticmethod
    def _fill_multiple_choice(
        container: Any,
        question: FormQuestion,
        target_val: str,
    ) -> tuple[str, str]:
        radios = container.locator('[role="radio"], input[type="radio"]')
        count = radios.count()
        if count == 0:
            return "locator_missing", f"No radio options found for '{question.title}'."

        norm_target = _norm_text(target_val)
        matched_idx: int | None = None
        other_idx: int | None = None

        for i in range(count):
            r = radios.nth(i)
            label = (
                r.get_attribute("data-value")
                or r.get_attribute("aria-label")
                or r.get_attribute("value")
                or r.inner_text()
                or ""
            )
            if r.get_attribute("data-other-option") or _norm_text(label) == "other":
                other_idx = i
                continue
            if _norm_text(label) == norm_target:
                matched_idx = i
                break

        if matched_idx is not None:
            chosen = radios.nth(matched_idx)
            chosen.click()
            if not _is_checked_state(chosen):
                return "validation_failed", f"Radio option '{target_val}' failed verification on '{question.title}'."
            return "", ""

        if other_idx is not None and question.validation.get("has_other_option"):
            other_radio = radios.nth(other_idx)
            other_radio.click()
            other_input = container.locator('input[type="text"], input[aria-label*="Other" i]').first
            if other_input.count() > 0:
                other_input.fill(target_val)
                if not _is_checked_state(other_radio):
                    return "validation_failed", f"Could not verify 'Other' radio on '{question.title}'."
                return "", ""

        return (
            "option_mismatch",
            f"Option '{target_val}' does not exist on multiple-choice question '{question.title}'.",
        )

    @staticmethod
    def _fill_checkboxes(
        container: Any,
        question: FormQuestion,
        target_vals: list[str],
    ) -> tuple[str, str]:
        boxes = container.locator('[role="checkbox"], input[type="checkbox"]')
        count = boxes.count()
        if count == 0:
            return "locator_missing", f"No checkbox options found for '{question.title}'."

        label_to_idx: dict[str, int] = {}
        other_idx: int | None = None
        for i in range(count):
            cb = boxes.nth(i)
            label = (
                cb.get_attribute("data-answer-value")
                or cb.get_attribute("data-value")
                or cb.get_attribute("aria-label")
                or cb.get_attribute("value")
                or cb.inner_text()
                or ""
            )
            if cb.get_attribute("data-other-option") or _norm_text(label) == "other":
                other_idx = i
                continue
            norm = _norm_text(label)
            if norm:
                label_to_idx[norm] = i

        for wanted in target_vals:
            norm_wanted = _norm_text(wanted)
            idx = label_to_idx.get(norm_wanted)
            if idx is None:
                if other_idx is not None and question.validation.get("has_other_option"):
                    other_cb = boxes.nth(other_idx)
                    if not _is_checked_state(other_cb):
                        other_cb.click()
                    other_input = container.locator('input[type="text"], input[aria-label*="Other" i]').first
                    if other_input.count() > 0:
                        other_input.fill(wanted)
                    continue
                return (
                    "option_mismatch",
                    f"Checkbox option '{wanted}' does not exist on '{question.title}'.",
                )

            target_cb = boxes.nth(idx)
            if not _is_checked_state(target_cb):
                target_cb.click()
            if not _is_checked_state(target_cb):
                return (
                    "validation_failed",
                    f"Checkbox '{wanted}' did not remain checked on '{question.title}'.",
                )

        return "", ""

    @staticmethod
    def _fill_dropdown(
        page: Any,
        container: Any,
        question: FormQuestion,
        target_val: str,
    ) -> tuple[str, str]:
        norm_target = _norm_text(target_val)
        native_select = container.locator("select").first
        if native_select.count() > 0:
            opts = native_select.locator("option")
            for i in range(opts.count()):
                opt = opts.nth(i)
                txt = opt.inner_text() or ""
                if _norm_text(txt) == norm_target:
                    val_attr = opt.get_attribute("value") or txt
                    native_select.select_option(value=val_attr)
                    return "", ""
            return "option_mismatch", f"Dropdown option '{target_val}' not found on '{question.title}'."

        listbox = container.locator('[role="listbox"]').first
        if listbox.count() == 0:
            return "locator_missing", f"Could not locate dropdown control for '{question.title}'."

        listbox.click()
        page.wait_for_timeout(200)

        options = page.locator('[role="option"]')
        matched_el = None
        for i in range(options.count()):
            opt = options.nth(i)
            try:
                if not opt.is_visible():
                    continue
            except Exception:
                pass
            txt = opt.get_attribute("data-value") or opt.inner_text() or ""
            if _norm_text(txt) == norm_target:
                matched_el = opt
                break

        if matched_el is None:
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            return "option_mismatch", f"Dropdown option '{target_val}' not found on '{question.title}'."

        matched_el.click()
        page.wait_for_timeout(150)
        return "", ""

    @staticmethod
    def _fill_date(container: Any, question: FormQuestion, date_val: str) -> tuple[str, str]:
        m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", date_val.strip())
        if not m:
            return "validation_failed", f"Date '{date_val}' for '{question.title}' must be YYYY-MM-DD."
        year, month, day = m.group(1), m.group(2), m.group(3)

        native_date = container.locator('input[type="date"]').first
        if native_date.count() > 0:
            native_date.fill(f"{year}-{month}-{day}")
            if native_date.input_value() != f"{year}-{month}-{day}":
                return "validation_failed", f"Date input verification failed on '{question.title}'."
            return "", ""

        month_inp = container.locator('input[aria-label="Month" i]').first
        day_inp = container.locator('input[aria-label*="Day" i]').first
        year_inp = container.locator('input[aria-label="Year" i]').first
        if month_inp.count() > 0 and day_inp.count() > 0 and year_inp.count() > 0:
            month_inp.fill(month)
            day_inp.fill(day)
            year_inp.fill(year)
            return "", ""

        return "locator_missing", f"Could not locate date input(s) for '{question.title}'."

    @staticmethod
    def _fill_time(page: Any, container: Any, question: FormQuestion, time_val: str) -> tuple[str, str]:
        m = re.match(r"^(\d{2}):(\d{2})$", time_val.strip())
        if not m:
            return "validation_failed", f"Time '{time_val}' for '{question.title}' must be HH:MM."
        hour_24, minute = int(m.group(1)), m.group(2)

        native_time = container.locator('input[type="time"]').first
        if native_time.count() > 0:
            formatted = f"{hour_24:02d}:{minute}"
            native_time.fill(formatted)
            if native_time.input_value() != formatted:
                return "validation_failed", f"Time input verification failed on '{question.title}'."
            return "", ""

        hr_inp = container.locator('input[aria-label="Hour" i]').first
        mn_inp = container.locator('input[aria-label="Minute" i]').first
        if hr_inp.count() > 0 and mn_inp.count() > 0:
            ampm_box = container.locator('[role="listbox"]').first
            if ampm_box.count() > 0:
                ampm_label = "PM" if hour_24 >= 12 else "AM"
                hr_12 = hour_24 % 12 or 12
                hr_inp.fill(f"{hr_12:02d}")
                mn_inp.fill(minute)
                ampm_box.click()
                page.wait_for_timeout(150)
                opt = page.locator(f'[role="option"][data-value="{ampm_label}"], [role="option"]:has-text("{ampm_label}")').first
                if opt.count() > 0:
                    opt.click()
            else:
                hr_inp.fill(f"{hour_24:02d}")
                mn_inp.fill(minute)
            return "", ""

        return "locator_missing", f"Could not locate time input(s) for '{question.title}'."

    @staticmethod
    def _fill_scale_or_rating(
        container: Any,
        question: FormQuestion,
        target_val: str,
    ) -> tuple[str, str]:
        radios = container.locator('[role="radio"], input[type="radio"]')
        count = radios.count()
        if count == 0:
            return "locator_missing", f"No scale/rating options found for '{question.title}'."

        clean_target = target_val.strip()
        for i in range(count):
            r = radios.nth(i)
            val = (r.get_attribute("data-value") or r.get_attribute("value") or "").strip()
            aria = (r.get_attribute("aria-label") or "").strip()
            txt = (r.inner_text() or "").strip()
            if (
                val == clean_target
                or txt == clean_target
                or re.match(rf"^{re.escape(clean_target)}(?:\s+stars?)?$", aria, re.I)
            ):
                r.click()
                if not _is_checked_state(r):
                    return "validation_failed", f"Scale value '{clean_target}' failed verification on '{question.title}'."
                return "", ""

        return "option_mismatch", f"Scale/rating value '{clean_target}' not found on '{question.title}'."

    @staticmethod
    def _fill_mc_grid(
        container: Any,
        question: FormQuestion,
        row_map: dict[str, str],
    ) -> tuple[str, str]:
        row_groups = container.locator('[role="radiogroup"]')
        g_count = row_groups.count()
        if g_count == 0:
            return "locator_missing", f"No grid rows found for '{question.title}'."

        group_by_norm: dict[str, Any] = {}
        for i in range(g_count):
            rg = row_groups.nth(i)
            label = rg.get_attribute("aria-label") or f"Row {i + 1}"
            group_by_norm[_norm_text(label)] = rg

        for row_label, col_choice in row_map.items():
            rg = group_by_norm.get(_norm_text(row_label))
            if rg is None:
                return "option_mismatch", f"Grid row '{row_label}' not found on '{question.title}'."
            radios = rg.locator('[role="radio"], input[type="radio"]')
            matched = False
            for j in range(radios.count()):
                r = radios.nth(j)
                lbl = r.get_attribute("data-value") or r.get_attribute("aria-label") or r.get_attribute("value") or ""
                if _norm_text(lbl) == _norm_text(col_choice):
                    r.click()
                    if not _is_checked_state(r):
                        return "validation_failed", f"Grid choice '{row_label}={col_choice}' failed verification."
                    matched = True
                    break
            if not matched:
                return "option_mismatch", f"Grid column '{col_choice}' not found for row '{row_label}'."
        return "", ""

    @staticmethod
    def _fill_cb_grid(
        container: Any,
        question: FormQuestion,
        row_map: dict[str, list[str]],
    ) -> tuple[str, str]:
        row_groups = container.locator('[role="group"]')
        g_count = row_groups.count()
        if g_count == 0:
            return "locator_missing", f"No checkbox grid rows found for '{question.title}'."

        group_by_norm: dict[str, Any] = {}
        for i in range(g_count):
            cg = row_groups.nth(i)
            label = cg.get_attribute("aria-label") or f"Row {i + 1}"
            group_by_norm[_norm_text(label)] = cg

        for row_label, col_choices in row_map.items():
            cg = group_by_norm.get(_norm_text(row_label))
            if cg is None:
                return "option_mismatch", f"Grid row '{row_label}' not found on '{question.title}'."
            boxes = cg.locator('[role="checkbox"], input[type="checkbox"]')
            for wanted in col_choices:
                matched = False
                for j in range(boxes.count()):
                    cb = boxes.nth(j)
                    lbl = (
                        cb.get_attribute("data-answer-value")
                        or cb.get_attribute("data-value")
                        or cb.get_attribute("aria-label")
                        or cb.get_attribute("value")
                        or ""
                    )
                    if _norm_text(lbl) == _norm_text(wanted):
                        if not _is_checked_state(cb):
                            cb.click()
                        if not _is_checked_state(cb):
                            return "validation_failed", f"Checkbox grid '{row_label}={wanted}' failed verification."
                        matched = True
                        break
                if not matched:
                    return "option_mismatch", f"Checkbox grid column '{wanted}' not found for '{row_label}'."
        return "", ""

    def _handle_file_upload(
        self,
        container: Any,
        question: FormQuestion,
        configured_path: str,
    ) -> tuple[str, str]:
        if not self.allow_file_upload:
            return (
                "unsupported_field",
                f"File upload question '{question.title}' requires manual or explicitly enabled upload handling.",
            )
        file_path = Path(configured_path.strip())
        if not configured_path.strip() or not file_path.exists() or not file_path.is_file():
            return (
                "unsupported_field",
                f"Configured file for '{question.title}' does not exist locally.",
            )
        file_inp = container.locator('input[type="file"]').first
        if file_inp.count() == 0:
            return (
                "unsupported_field",
                f"File upload '{question.title}' does not expose a direct file input (Drive sign-in may be required).",
            )
        file_inp.set_input_files(str(file_path))
        return "", ""

    # ------------------------------------------------------------------
    # DOM Discovery, Locator Matching & Safety Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _validate_url(form_url: str, allow_local_fixture: bool = False) -> str | None:
        raw = (form_url or "").strip()
        if allow_local_fixture:
            parsed = urlparse(raw)
            if parsed.scheme == "file" or parsed.hostname in {"127.0.0.1", "localhost"}:
                return raw
        res = validate_google_form_url(raw)
        return (res.normalized_value or raw) if res.is_valid else None

    def _check_access_gates(self, page: Any, source_row: int) -> FillResult | None:
        gate = page.evaluate(
            """() => {
                const clean = (t) => (t || "").replace(/\\s+/g, " ").trim();
                const body = clean(document.body ? document.body.innerText : "");
                const url = window.location.href || "";
                const hasCaptcha = Boolean(
                    document.querySelector('iframe[src*="recaptcha"], .g-recaptcha, [data-sitekey]')
                ) || /verify you are human|unusual traffic from your computer/i.test(body);
                const hasListitem = Boolean(document.querySelector('div[role="listitem"], [data-question-id]'));
                const requiresLogin = url.includes("accounts.google.com") || (
                    /you need permission|this form can only be viewed by users in the owner|sign in to continue/i.test(body)
                    && !hasListitem
                );
                const isClosed = /no longer accepting responses/i.test(body);
                const notFound = /sorry, the file you have requested does not exist|page not found/i.test(body) && !hasListitem;
                return { hasCaptcha, requiresLogin, isClosed, notFound };
            }"""
        )
        if gate.get("hasCaptcha"):
            shot = self.browser_manager.capture_screenshot(page, prefix=f"captcha_row_{source_row}")
            return FillResult(
                record_index=0,
                source_row=source_row,
                success=False,
                outcome=SubmissionOutcome.FAILED.value,
                error_category="captcha_detected",
                error_message="CAPTCHA detected; automation stopped safely without bypassing.",
                screenshot_path=str(shot) if shot else "",
            )
        if gate.get("requiresLogin"):
            shot = self.browser_manager.capture_screenshot(page, prefix=f"login_row_{source_row}")
            return FillResult(
                record_index=0,
                source_row=source_row,
                success=False,
                outcome=SubmissionOutcome.FAILED.value,
                error_category="access_blocked",
                error_message="Google Form requires authentication/permission; stopping safely.",
                screenshot_path=str(shot) if shot else "",
            )
        if gate.get("isClosed") or gate.get("notFound"):
            shot = self.browser_manager.capture_screenshot(page, prefix=f"closed_row_{source_row}")
            return FillResult(
                record_index=0,
                source_row=source_row,
                success=False,
                outcome=SubmissionOutcome.FAILED.value,
                error_category="access_blocked",
                error_message="Google Form is closed or unavailable.",
                screenshot_path=str(shot) if shot else "",
            )
        return None

    @staticmethod
    def _discover_visible_question_blocks(page: Any) -> list[dict[str, Any]]:
        return page.evaluate(
            """() => {
                const clean = (t) => (t || "").replace(/\\u00a0/g, " ").replace(/\\s+/g, " ").trim();
                const isVisible = (el) => {
                    if (!el) return false;
                    const s = window.getComputedStyle(el);
                    if (s.display === "none" || s.visibility === "hidden") return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 || r.height > 0 || el.offsetParent !== null;
                };
                const nodes = [...document.querySelectorAll('div[role="listitem"], [data-question-id], fieldset.question-item, .question-item')];
                const blocks = [];
                nodes.forEach((el, domIdx) => {
                    if (!isVisible(el)) return;
                    const paramsEl = el.hasAttribute("data-params") ? el : el.querySelector("[data-params]");
                    const paramsRaw = paramsEl ? (paramsEl.getAttribute("data-params") || "") : "";
                    const heading = el.querySelector('[role="heading"], [data-question-title], legend, label');
                    const rawTitle = heading ? clean(heading.innerText || heading.textContent) : "";
                    const title = rawTitle.replace(/\\s*\\*$/, "").replace(/\\s*Required question$/i, "").trim();
                    const req = Boolean(
                        el.querySelector('[aria-label*="Required" i], [aria-required="true"], [required], .vnumgf')
                    ) || /\\*\\s*$/.test(rawTitle);
                    const attrId = el.getAttribute("data-question-id") || "";
                    const entryNames = [...el.querySelectorAll('[name^="entry."]')].map((i) => i.getAttribute("name"));
                    blocks.push({
                        dom_index: domIdx,
                        title,
                        required: req,
                        params_raw: paramsRaw,
                        data_question_id: attrId,
                        entry_names: entryNames,
                    });
                });
                return blocks;
            }"""
        )

    @staticmethod
    def _match_block_to_question(
        block: dict[str, Any],
        questions: list[FormQuestion],
    ) -> FormQuestion | None:
        params_raw = str(block.get("params_raw", ""))
        attr_qid = str(block.get("data_question_id", ""))
        entry_names = set(block.get("entry_names") or [])
        norm_block_title = _norm_text(str(block.get("title", "")))

        # 1. Stable locator metadata match (item_id, entry_id, data_question_id)
        for q in questions:
            meta = q.locator_metadata or {}
            item_id = meta.get("data_item_id")
            if item_id and f"[{item_id}," in params_raw:
                return q
            for eid in meta.get("entry_ids") or []:
                if f"entry.{eid}" in entry_names or f"[{eid}," in params_raw:
                    return q
            if attr_qid and meta.get("data_question_id") == attr_qid:
                return q

        # 2. Exact normalized heading title match
        if norm_block_title:
            for q in questions:
                if _norm_text(q.title) == norm_block_title:
                    return q

        return None

    @staticmethod
    def _section_signature(blocks: list[dict[str, Any]]) -> str:
        return "|".join(f"{b.get('data_question_id', '')}:{b.get('title', '')}" for b in blocks)

    @staticmethod
    def _has_inline_validation_error(page: Any) -> bool:
        return bool(
            page.evaluate(
                """() => {
                    const alerts = [...document.querySelectorAll('[role="alert"]')];
                    return alerts.some((a) => {
                        const s = window.getComputedStyle(a);
                        const r = a.getBoundingClientRect();
                        return s.display !== "none" && s.visibility !== "hidden" && (r.width > 0 || r.height > 0);
                    });
                }"""
            )
        )

    @staticmethod
    def _find_nav_button(page: Any, label: str) -> Any | None:
        loc = page.locator('div[role="button"], button, input[type="submit"]').filter(
            has_text=re.compile(rf"^\s*{re.escape(label)}\s*$", re.IGNORECASE)
        )
        for i in range(loc.count()):
            btn = loc.nth(i)
            try:
                if btn.is_visible():
                    return btn
            except Exception:
                continue
        # Fallback for <input type="submit" value="Submit">
        if label.lower() == "submit":
            inp_sub = page.locator('input[type="submit"]').first
            if inp_sub.count() > 0:
                try:
                    if inp_sub.is_visible():
                        return inp_sub
                except Exception:
                    pass
        return None


def _is_checked_state(locator: Any) -> bool:
    try:
        aria = locator.get_attribute("aria-checked")
        if aria is not None:
            return aria.lower() == "true"
        return bool(locator.is_checked())
    except Exception:
        return False
