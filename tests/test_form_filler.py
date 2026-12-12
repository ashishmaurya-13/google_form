"""Tests for Google Form filling, multi-section navigation, verification, and error handling (`core.form_filler`)."""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from typing import Any

from config.constants import SubmissionOutcome
from core.field_mapper import FieldMapping, RecordValidationResult
from core.form_analyzer import FormQuestion, FormSchema
from core.form_filler import FormFiller


class _FakeElement:
    """Simulated DOM element backing Playwright Locator calls."""

    def __init__(
        self,
        tag: str = "div",
        attrs: dict[str, str] | None = None,
        text: str = "",
        visible: bool = True,
        children: list[_FakeElement] | None = None,
        on_click: Any = None,
    ) -> None:
        self.tag = tag
        self.attrs = dict(attrs or {})
        self.text = text
        self.visible = visible
        self.children = list(children or [])
        self.value = self.attrs.get("value", "")
        self.checked = False
        self.on_click = on_click

    def get_attribute(self, name: str) -> str | None:
        if name == "aria-checked" and self.attrs.get("role") in {"radio", "checkbox"}:
            return "true" if self.checked else "false"
        return self.attrs.get(name)

    def inner_text(self) -> str:
        return self.text

    def is_visible(self) -> bool:
        return self.visible

    def is_checked(self) -> bool:
        return self.checked

    def fill(self, val: str) -> None:
        self.value = val

    def input_value(self) -> str:
        return self.value

    def select_option(self, value: str | None = None) -> None:
        self.value = value or ""

    def click(self, timeout: int | None = None) -> None:
        role = self.attrs.get("role", "")
        if role == "radio" or self.attrs.get("type") == "radio":
            # Radio group single selection handled by parent if tracked; mark checked
            self.checked = True
        elif role == "checkbox" or self.attrs.get("type") == "checkbox":
            self.checked = not self.checked
        if self.on_click is not None:
            self.on_click(self)


class _FakeLocator:
    """Minimal Playwright Locator wrapper around `_FakeElement` lists."""

    def __init__(self, elements: list[_FakeElement], page: _FakePage | None = None) -> None:
        self._elements = elements
        self._page = page

    @property
    def first(self) -> _FakeLocator:
        return _FakeLocator(self._elements[:1], self._page)

    def nth(self, index: int) -> _FakeLocator:
        if 0 <= index < len(self._elements):
            return _FakeLocator([self._elements[index]], self._page)
        return _FakeLocator([], self._page)

    def count(self) -> int:
        return len(self._elements)

    def filter(self, has_text: Any = None) -> _FakeLocator:
        if has_text is None:
            return self
        matched = []
        for el in self._elements:
            txt = el.text or el.attrs.get("value", "") or el.attrs.get("aria-label", "")
            if hasattr(has_text, "search") and has_text.search(txt):
                matched.append(el)
            elif isinstance(has_text, str) and has_text in txt:
                matched.append(el)
        return _FakeLocator(matched, self._page)

    def locator(self, selector: str) -> _FakeLocator:
        found: list[_FakeElement] = []
        for root in self._elements:
            found.extend(_match_selector(root, selector))
        return _FakeLocator(found, self._page)

    def __getattr__(self, item: str) -> Any:
        if not self._elements:
            raise IndexError(f"Empty locator when accessing {item}")
        return getattr(self._elements[0], item)


def _walk(el: _FakeElement) -> list[_FakeElement]:
    out = [el]
    for ch in el.children:
        out.extend(_walk(ch))
    return out


def _match_selector(root: _FakeElement, selector: str) -> list[_FakeElement]:
    parts = [p.strip() for p in selector.split(",")]
    matched: list[_FakeElement] = []
    all_nodes = _walk(root)
    for node in all_nodes:
        for p in parts:
            if p == "textarea" and node.tag == "textarea":
                matched.append(node)
                break
            if p == "select" and node.tag == "select":
                matched.append(node)
                break
            if p == "option" and node.tag == "option":
                matched.append(node)
                break
            if p == '[role="radio"]' and node.attrs.get("role") == "radio":
                matched.append(node)
                break
            if p == 'input[type="radio"]' and node.tag == "input" and node.attrs.get("type") == "radio":
                matched.append(node)
                break
            if p == '[role="checkbox"]' and node.attrs.get("role") == "checkbox":
                matched.append(node)
                break
            if p == 'input[type="checkbox"]' and node.tag == "input" and node.attrs.get("type") == "checkbox":
                matched.append(node)
                break
            if p == '[role="radiogroup"]' and node.attrs.get("role") == "radiogroup":
                matched.append(node)
                break
            if p == '[role="group"]' and node.attrs.get("role") == "group":
                matched.append(node)
                break
            if p == '[role="listbox"]' and node.attrs.get("role") == "listbox":
                matched.append(node)
                break
            if p == '[role="option"]' and node.attrs.get("role") == "option":
                matched.append(node)
                break
            if p == 'input[type="date"]' and node.tag == "input" and node.attrs.get("type") == "date":
                matched.append(node)
                break
            if p == 'input[type="time"]' and node.tag == "input" and node.attrs.get("type") == "time":
                matched.append(node)
                break
            if p == 'input[type="file"]' and node.tag == "input" and node.attrs.get("type") == "file":
                matched.append(node)
                break
            if p == 'input[type="submit"]' and node.tag == "input" and node.attrs.get("type") == "submit":
                matched.append(node)
                break
            if p == 'div[role="button"]' and node.tag == "div" and node.attrs.get("role") == "button":
                matched.append(node)
                break
            if p == "button" and node.tag == "button":
                matched.append(node)
                break
            if p.startswith('input:not([type="hidden"])') and node.tag == "input" and node.attrs.get("type") not in {"hidden", "radio", "checkbox", "file"}:
                matched.append(node)
                break
            if p == 'div[role="listitem"]' and node.attrs.get("role") == "listitem":
                matched.append(node)
                break
            if p == '[data-question-id]' and "data-question-id" in node.attrs:
                matched.append(node)
                break
    return matched


class _FakeKeyboard:
    def press(self, key: str) -> None:
        pass


class _FakePage:
    """In-memory multi-section Google Form simulator supporting DOM queries and Submit verification."""

    def __init__(self, sections: list[dict[str, Any]], submit_behavior: str = "confirm") -> None:
        self.sections = sections
        self.section_idx = 0
        self.url = "https://docs.google.com/forms/d/e/test/viewform"
        self.submit_behavior = submit_behavior  # "confirm" | "validation_error" | "timeout" | "click_error"
        self.submitted_clicked = False
        self.closed = False
        self.has_alert = False
        self.gate_state: dict[str, bool] = {}
        self.keyboard = _FakeKeyboard()
        self.popup_options: list[_FakeElement] = []

    def _current(self) -> dict[str, Any]:
        return self.sections[self.section_idx]

    def locator(self, selector: str) -> _FakeLocator:
        if selector == '[role="option"]':
            return _FakeLocator(self.popup_options, self)

        cur = self._current()
        if "listitem" in selector:
            return _FakeLocator(cur["blocks"], self)
        if 'role="button"' in selector:
            return _FakeLocator(cur["buttons"], self)
        if selector == 'input[type="submit"]':
            return _FakeLocator([b for b in cur["buttons"] if b.tag == "input"], self)
        return _FakeLocator([], self)

    def evaluate(self, script: str) -> Any:
        if "hasCaptcha" in script:
            return dict(self.gate_state)
        if "alerts" in script:
            return self.has_alert
        if "has_confirm_marker" in script:
            if self.submit_behavior == "confirm" and self.submitted_clicked:
                return {
                    "url": "https://docs.google.com/forms/d/e/test/formResponse",
                    "body_text": "Your response has been recorded. Submit another response",
                    "has_submit": False,
                    "has_alert": False,
                    "has_confirm_marker": True,
                }
            if self.submit_behavior == "validation_error" and self.submitted_clicked:
                return {
                    "url": self.url,
                    "body_text": "This is a required question",
                    "has_submit": True,
                    "has_alert": True,
                    "has_confirm_marker": False,
                }
            return {
                "url": self.url,
                "body_text": "Form",
                "has_submit": True,
                "has_alert": False,
                "has_confirm_marker": False,
            }

        # _discover_visible_question_blocks
        cur = self._current()
        blocks = []
        for idx, b in enumerate(cur["blocks"]):
            blocks.append(
                {
                    "dom_index": idx,
                    "title": b.attrs.get("data-title", ""),
                    "required": b.attrs.get("data-required") == "true",
                    "params_raw": b.attrs.get("data-params", ""),
                    "data_question_id": b.attrs.get("data-question-id", ""),
                    "entry_names": [],
                }
            )
        return blocks

    def wait_for_timeout(self, ms: int) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class _FakeBrowserManager:
    """BrowserManager double tracking start/stop cleanup and screenshot capture."""

    def __init__(self, page: _FakePage | None = None, fail_nav: bool = False, crash_on_new_page: bool = False) -> None:
        self.headless = True
        self._page = page
        self._context = None
        self.fail_nav = fail_nav
        self.crash_on_new_page = crash_on_new_page
        self.started = False
        self.stopped = False
        self.screenshots: list[str] = []

    def start(self) -> Any:
        self.started = True
        self._context = object()
        return self._context

    def new_page(self) -> Any:
        if self.crash_on_new_page:
            raise RuntimeError("Simulated Playwright crash")
        return self._page

    def navigate_safely(self, page: Any, url: str) -> Any:
        class _Nav:
            def __init__(self, ok: bool, err: str = "") -> None:
                self.success = ok
                self.url = url
                self.error_message = err

        if self.fail_nav:
            return _Nav(False, "HTTP 404")
        return _Nav(True)

    def capture_screenshot(self, page: Any, prefix: str = "diag") -> Path:
        p = Path(f"logs/screenshots/{prefix}.png")
        self.screenshots.append(str(p))
        return p

    def stop(self) -> None:
        self.stopped = True
        self._context = None


def _build_two_section_simulator(submit_behavior: str = "confirm") -> tuple[_FakePage, FormSchema, list[FieldMapping]]:
    page_holder: dict[str, _FakePage] = {}

    def _on_next(_btn: _FakeElement) -> None:
        page_holder["page"].section_idx = 1

    def _on_submit(btn: _FakeElement) -> None:
        p = page_holder["page"]
        if p.submit_behavior == "click_error":
            raise TimeoutError("Submit click timed out")
        p.submitted_clicked = True

    def _open_dropdown(_lb: _FakeElement) -> None:
        p = page_holder["page"]
        p.popup_options = [
            _FakeElement("div", {"role": "option", "data-value": "CSE"}, text="CSE"),
            _FakeElement("div", {"role": "option", "data-value": "IT"}, text="IT"),
        ]

    # Section 1 blocks: short_answer, paragraph, multiple_choice, checkboxes, dropdown
    b_name = _FakeElement(
        "div",
        {"role": "listitem", "data-question-id": "q_name", "data-title": "Full Name", "data-required": "true"},
        children=[_FakeElement("input", {"type": "text"})],
    )
    b_bio = _FakeElement(
        "div",
        {"role": "listitem", "data-question-id": "q_bio", "data-title": "Bio", "data-required": "false"},
        children=[_FakeElement("textarea")],
    )
    b_level = _FakeElement(
        "div",
        {"role": "listitem", "data-question-id": "q_level", "data-title": "Experience", "data-required": "true"},
        children=[
            _FakeElement("div", {"role": "radio", "data-value": "Junior"}),
            _FakeElement("div", {"role": "radio", "data-value": "Senior"}),
        ],
    )
    b_tracks = _FakeElement(
        "div",
        {"role": "listitem", "data-question-id": "q_tracks", "data-title": "Tracks", "data-required": "false"},
        children=[
            _FakeElement("div", {"role": "checkbox", "data-answer-value": "AI & ML"}),
            _FakeElement("div", {"role": "checkbox", "data-answer-value": "Cloud"}),
        ],
    )
    b_dept = _FakeElement(
        "div",
        {"role": "listitem", "data-question-id": "q_dept", "data-title": "Department", "data-required": "true"},
        children=[_FakeElement("div", {"role": "listbox"}, text="Choose", on_click=_open_dropdown)],
    )

    # Section 2 blocks: date, time, linear_scale, rating, mc_grid, cb_grid
    b_date = _FakeElement(
        "div",
        {"role": "listitem", "data-question-id": "q_date", "data-title": "Start Date", "data-required": "true"},
        children=[_FakeElement("input", {"type": "date"})],
    )
    b_time = _FakeElement(
        "div",
        {"role": "listitem", "data-question-id": "q_time", "data-title": "Time Slot", "data-required": "false"},
        children=[_FakeElement("input", {"type": "time"})],
    )
    b_scale = _FakeElement(
        "div",
        {"role": "listitem", "data-question-id": "q_scale", "data-title": "Satisfaction", "data-required": "false"},
        children=[
            _FakeElement("div", {"role": "radio", "data-value": "4"}),
            _FakeElement("div", {"role": "radio", "data-value": "5"}),
        ],
    )
    b_rating = _FakeElement(
        "div",
        {"role": "listitem", "data-question-id": "q_rating", "data-title": "Rating", "data-required": "false"},
        children=[
            _FakeElement("div", {"role": "radio", "data-value": "5", "aria-label": "5 stars"}),
        ],
    )
    b_mc_grid = _FakeElement(
        "div",
        {"role": "listitem", "data-question-id": "q_mc_grid", "data-title": "Skills", "data-required": "false"},
        children=[
            _FakeElement(
                "div",
                {"role": "radiogroup", "aria-label": "Python"},
                children=[_FakeElement("div", {"role": "radio", "data-value": "Advanced"})],
            )
        ],
    )
    b_cb_grid = _FakeElement(
        "div",
        {"role": "listitem", "data-question-id": "q_cb_grid", "data-title": "Availability", "data-required": "false"},
        children=[
            _FakeElement(
                "div",
                {"role": "group", "aria-label": "Monday"},
                children=[
                    _FakeElement("div", {"role": "checkbox", "data-answer-value": "AM"}),
                    _FakeElement("div", {"role": "checkbox", "data-answer-value": "PM"}),
                ],
            )
        ],
    )

    sections = [
        {
            "blocks": [b_name, b_bio, b_level, b_tracks, b_dept],
            "buttons": [_FakeElement("div", {"role": "button"}, text="Next", on_click=_on_next)],
        },
        {
            "blocks": [b_date, b_time, b_scale, b_rating, b_mc_grid, b_cb_grid],
            "buttons": [_FakeElement("div", {"role": "button"}, text="Submit", on_click=_on_submit)],
        },
    ]
    fake_page = _FakePage(sections=sections, submit_behavior=submit_behavior)
    page_holder["page"] = fake_page

    questions = [
        FormQuestion("q_name", "Full Name", "short_answer", True, locator_metadata={"data_question_id": "q_name"}),
        FormQuestion("q_bio", "Bio", "paragraph", False, locator_metadata={"data_question_id": "q_bio"}),
        FormQuestion("q_level", "Experience", "multiple_choice", True, options=["Junior", "Senior"], locator_metadata={"data_question_id": "q_level"}),
        FormQuestion("q_tracks", "Tracks", "checkboxes", False, options=["AI & ML", "Cloud"], locator_metadata={"data_question_id": "q_tracks"}),
        FormQuestion("q_dept", "Department", "dropdown", True, options=["CSE", "IT"], locator_metadata={"data_question_id": "q_dept"}),
        FormQuestion("q_date", "Start Date", "date", True, locator_metadata={"data_question_id": "q_date"}),
        FormQuestion("q_time", "Time Slot", "time", False, locator_metadata={"data_question_id": "q_time"}),
        FormQuestion("q_scale", "Satisfaction", "linear_scale", False, options=["4", "5"], locator_metadata={"data_question_id": "q_scale"}),
        FormQuestion("q_rating", "Rating", "rating", False, options=["5"], locator_metadata={"data_question_id": "q_rating"}),
        FormQuestion("q_mc_grid", "Skills", "multiple_choice_grid", False, locator_metadata={"data_question_id": "q_mc_grid"}),
        FormQuestion("q_cb_grid", "Availability", "checkbox_grid", False, locator_metadata={"data_question_id": "q_cb_grid"}),
    ]
    schema = FormSchema(
        form_url="https://docs.google.com/forms/d/e/test/viewform",
        form_title="Full Integration Form",
        questions=questions,
        total_sections=2,
    )
    mappings = [
        FieldMapping(source_column=q.title, question_id=q.question_id, question_title=q.title, field_type=q.field_type, required=q.required)
        for q in questions
    ]
    return fake_page, schema, mappings


def _valid_record() -> RecordValidationResult:
    return RecordValidationResult(
        source_row=2,
        status="READY",
        answers={
            "q_name": "Alice Smith",
            "q_bio": "Line 1\nLine 2",
            "q_level": "Senior",
            "q_tracks": ["AI & ML", "Cloud"],
            "q_dept": "CSE",
            "q_date": "2026-05-15",
            "q_time": "14:30",
            "q_scale": "5",
            "q_rating": "5",
            "q_mc_grid": {"Python": "Advanced"},
            "q_cb_grid": {"Monday": ["AM", "PM"]},
        },
    )


class TestFormFiller(unittest.TestCase):
    """Verify all question types, multi-section navigation, confirmation detection, and safety."""

    def test_fill_all_supported_types_multi_section_and_submit_confirm(self) -> None:
        page, schema, mappings = _build_two_section_simulator(submit_behavior="confirm")
        bm = _FakeBrowserManager(page)
        filler = FormFiller(browser_manager=bm)  # type: ignore[arg-type]

        res = filler.fill_and_submit(schema, mappings, _valid_record(), record_index=1, dry_run=False)

        self.assertTrue(res.success)
        self.assertEqual(res.outcome, SubmissionOutcome.SUCCESS.value)
        self.assertEqual(len(res.filled_questions), 11)
        self.assertTrue(page.submitted_clicked)
        self.assertIn("Confirmation detected", res.confirmation_evidence)
        self.assertTrue(page.closed)
        self.assertTrue(bm.stopped)

    def test_preview_mode_never_clicks_submit(self) -> None:
        page, schema, mappings = _build_two_section_simulator(submit_behavior="confirm")
        bm = _FakeBrowserManager(page)
        filler = FormFiller(browser_manager=bm)  # type: ignore[arg-type]

        res = filler.fill_and_submit(schema, mappings, _valid_record(), record_index=1, dry_run=True)

        self.assertTrue(res.success)
        self.assertTrue(res.dry_run)
        self.assertFalse(page.submitted_clicked)
        self.assertIn("Submit NOT clicked", res.confirmation_evidence)

    def test_option_mismatch_fails_without_guessing_closest_match(self) -> None:
        page, schema, mappings = _build_two_section_simulator()
        bm = _FakeBrowserManager(page)
        filler = FormFiller(browser_manager=bm)  # type: ignore[arg-type]

        rec = _valid_record()
        rec.answers["q_level"] = "Mid-Level"  # Not in ["Junior", "Senior"]
        res = filler.fill_and_submit(schema, mappings, rec, record_index=1)

        self.assertFalse(res.success)
        self.assertEqual(res.outcome, SubmissionOutcome.FAILED.value)
        self.assertEqual(res.error_category, "option_mismatch")
        self.assertFalse(page.submitted_clicked)

    def test_missing_required_field_blocks_submission(self) -> None:
        page, schema, mappings = _build_two_section_simulator()
        bm = _FakeBrowserManager(page)
        filler = FormFiller(browser_manager=bm)  # type: ignore[arg-type]

        rec = _valid_record()
        del rec.answers["q_dept"]
        res = filler.fill_and_submit(schema, mappings, rec, record_index=1)

        self.assertFalse(res.success)
        self.assertEqual(res.outcome, SubmissionOutcome.NEEDS_REVIEW.value)
        self.assertFalse(page.submitted_clicked)

    def test_missing_or_changed_locator_stops_safely(self) -> None:
        page, schema, mappings = _build_two_section_simulator()
        # Rename DOM block title & remove data-question-id to simulate changed form
        page.sections[0]["blocks"][0].attrs["data-question-id"] = "changed_id"
        page.sections[0]["blocks"][0].attrs["data-title"] = "Totally Different Question"
        bm = _FakeBrowserManager(page)
        filler = FormFiller(browser_manager=bm)  # type: ignore[arg-type]

        res = filler.fill_and_submit(schema, mappings, _valid_record(), record_index=1)
        self.assertFalse(res.success)
        self.assertEqual(res.outcome, SubmissionOutcome.NEEDS_REVIEW.value)
        self.assertFalse(page.submitted_clicked)

    def test_unsupported_file_upload_and_unknown_mark_needs_review(self) -> None:
        b_file = _FakeElement("div", {"role": "listitem", "data-question-id": "q_file", "data-title": "CV"})
        b_unk = _FakeElement("div", {"role": "listitem", "data-question-id": "q_unk", "data-title": "Custom"})
        page = _FakePage([{"blocks": [b_file, b_unk], "buttons": [_FakeElement("div", {"role": "button"}, text="Submit")]}])
        schema = FormSchema(
            form_url="https://docs.google.com/forms/d/e/test/viewform",
            questions=[
                FormQuestion("q_file", "CV", "file_upload", False, locator_metadata={"data_question_id": "q_file"}),
                FormQuestion("q_unk", "Custom", "unknown", False, locator_metadata={"data_question_id": "q_unk"}),
            ],
        )
        mappings = [
            FieldMapping("CV", "q_file", "CV", "file_upload"),
            FieldMapping("Custom", "q_unk", "Custom", "unknown"),
        ]
        bm = _FakeBrowserManager(page)
        filler = FormFiller(browser_manager=bm)  # type: ignore[arg-type]

        res = filler.fill_and_submit(
            schema,
            mappings,
            {"source_row": 2, "status": "READY", "answers": {"q_file": "cv.pdf", "q_unk": "abc"}},
        )
        self.assertFalse(res.success)
        self.assertEqual(res.outcome, SubmissionOutcome.NEEDS_REVIEW.value)
        self.assertEqual(res.error_category, "unsupported_field")

    def test_submit_validation_error_vs_uncertain_timeout(self) -> None:
        # 1. Confirmed validation failure
        page_err, schema, mappings = _build_two_section_simulator(submit_behavior="validation_error")
        filler_err = FormFiller(browser_manager=_FakeBrowserManager(page_err))  # type: ignore[arg-type]
        res_err = filler_err.fill_and_submit(schema, mappings, _valid_record())
        self.assertEqual(res_err.outcome, SubmissionOutcome.FAILED.value)
        self.assertEqual(res_err.error_category, "validation_failed")

        # 2. Timeout clicking Submit -> UNCERTAIN (must NOT classify as FAILED or SUCCESS)
        page_to, schema2, mappings2 = _build_two_section_simulator(submit_behavior="click_error")
        bm_to = _FakeBrowserManager(page_to)
        filler_to = FormFiller(browser_manager=bm_to)  # type: ignore[arg-type]
        res_to = filler_to.fill_and_submit(schema2, mappings2, _valid_record())
        self.assertEqual(res_to.outcome, SubmissionOutcome.UNCERTAIN.value)
        self.assertEqual(res_to.error_category, "submit_timeout")
        self.assertTrue(len(bm_to.screenshots) >= 1)

    def test_browser_cleanup_on_exception(self) -> None:
        bm = _FakeBrowserManager(page=None, crash_on_new_page=True)
        filler = FormFiller(browser_manager=bm)  # type: ignore[arg-type]
        schema = FormSchema(form_url="https://docs.google.com/forms/d/e/test/viewform")
        res = filler.fill_and_submit(schema, [], _valid_record())

        self.assertFalse(res.success)
        self.assertEqual(res.error_category, "browser_error")
        self.assertTrue(bm.stopped)


if __name__ == "__main__":
    unittest.main()
