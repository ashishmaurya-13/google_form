"""Playwright-based Google Form inspection engine and structured schema models."""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

from core.browser_manager import BrowserManager
from services.logger import get_logger
from services.validation import validate_google_form_url

logger = get_logger(__name__)

# JavaScript executed inside the target page to inspect accessible DOM roles,
# labels, Google Forms attributes, and question metadata in a single pass.
_DOM_EXTRACT_SCRIPT = r"""
() => {
    const clean = (txt) => (txt || "").replace(/\u00a0/g, " ").replace(/\s+/g, " ").trim();

    const stripRequiredMarker = (title) => {
        return clean(title)
            .replace(/\s*\*$/, "")
            .replace(/\s*Required question$/i, "")
            .trim();
    };

    const parseDataParams = (raw) => {
        if (!raw) return { itemId: null, entryIds: [], typeCode: null, requiredHint: null };
        const result = { itemId: null, entryIds: [], typeCode: null, requiredHint: null };
        try {
            // Google Forms data-params begins with '%.@.[<itemId>,"<title>",null,<typeCode>,[[<entryId>,...]]'
            const stripped = raw.replace(/^%\.@\./, "");
            const itemMatch = stripped.match(/^\[(\d+),/);
            if (itemMatch) result.itemId = itemMatch[1];

            // Extract type code right after title/description slot if numeric
            const typeMatch = stripped.match(/^\[(?:\d+),"(?:[^"\\]|\\.)*",(?:null|"(?:[^"\\]|\\.)*"),(\d+),/);
            if (typeMatch) result.typeCode = parseInt(typeMatch[1], 10);

            // Extract entry IDs inside nested arrays [[123456789, ...]]
            const entryMatches = [...stripped.matchAll(/\[\[(\d{5,}),/g)];
            for (const m of entryMatches) {
                if (!result.entryIds.includes(m[1])) result.entryIds.push(m[1]);
            }
            // Fallback for multi-row grids where additional entries appear as ],[123456789,
            const extraEntries = [...stripped.matchAll(/\[(\d{5,}),null,(?:true|false)\]/g)];
            for (const m of extraEntries) {
                if (!result.entryIds.includes(m[1])) result.entryIds.push(m[1]);
            }
        } catch (e) {
            // Keep safe partial metadata
        }
        return result;
    };

    const isVisible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        if (style.display === "none" || style.visibility === "hidden") return false;
        const rect = el.getBoundingClientRect();
        return rect.width > 0 || rect.height > 0 || el.offsetParent !== null;
    };

    // Detect page-level access control, CAPTCHA, or closed form states
    const bodyText = clean(document.body ? document.body.innerText : "");
    const lowerBody = bodyText.toLowerCase();
    const pageUrl = window.location.href || "";

    const hasRecaptcha = Boolean(
        document.querySelector('iframe[src*="recaptcha"], .g-recaptcha, [data-sitekey]')
    ) || /verify you are human|unusual traffic from your computer/i.test(bodyText);

    const requiresLogin = pageUrl.includes("accounts.google.com") ||
        /you need permission|this form can only be viewed by users in the owner|sign in to continue/i.test(bodyText) &&
        !document.querySelector('div[role="listitem"]');

    const isClosed = /no longer accepting responses/i.test(bodyText);
    const isNotFound = /sorry, the file you have requested does not exist|page not found/i.test(bodyText) &&
        !document.querySelector('div[role="listitem"]');

    // Extract form title & description
    const h1 = document.querySelector('[role="heading"][aria-level="1"], .F9yp7e, h1');
    let formTitle = h1 ? clean(h1.innerText) : "";
    if (!formTitle) {
        formTitle = clean((document.title || "").replace(/\s*-\s*Google Forms\s*$/i, ""));
    }
    const formDescEl = document.querySelector(".cBGGJ, [data-form-description]");
    const formDescription = formDescEl ? clean(formDescEl.innerText) : "";

    // Extract current section title if present (outside question listitems)
    let sectionTitle = "";
    const sectionHeadings = [...document.querySelectorAll('[role="heading"][aria-level="2"], [data-section-title]')];
    for (const sh of sectionHeadings) {
        if (!sh.closest('div[role="listitem"]') && isVisible(sh)) {
            const txt = clean(sh.innerText);
            if (txt && txt !== formTitle) {
                sectionTitle = txt;
                break;
            }
        }
    }

    // Collect question containers
    let containers = [...document.querySelectorAll('div[role="listitem"]')].filter((el) => {
        if (!isVisible(el)) return false;
        const hasControl =
            el.hasAttribute("data-params") ||
            el.hasAttribute("data-file-upload") ||
            el.hasAttribute("data-question-id") ||
            Boolean(
                el.querySelector(
                    '[data-params], input, textarea, select, [role="radiogroup"], [role="group"], [role="listbox"], [role="checkbox"], [role="radio"], [role="textbox"], [data-question-id]'
                )
            );
        const hasHeading = Boolean(el.querySelector('[role="heading"], legend, label, [data-question-title]'));
        // Ignore pure section header / title cards that have no controls and no data-params
        return hasControl || (hasHeading && el.hasAttribute("data-question-id"));
    });

    // Fallback for semantic HTML test fixtures without role="listitem"
    if (containers.length === 0) {
        containers = [...document.querySelectorAll('[data-question-id], fieldset.question-item, .question-item')].filter(isVisible);
    }

    const extractOptionTexts = (elements) => {
        const opts = [];
        let hasOther = false;
        for (const optEl of elements) {
            if (!isVisible(optEl) && !optEl.hasAttribute("data-value")) continue;
            const rawVal = clean(
                optEl.getAttribute("data-value") ||
                optEl.getAttribute("data-answer-value") ||
                optEl.getAttribute("aria-label") ||
                optEl.innerText ||
                optEl.textContent
            );
            if (!rawVal) continue;
            if (/^other:?$/i.test(rawVal) || optEl.hasAttribute("data-other-option")) {
                hasOther = true;
                if (!opts.includes("Other")) opts.push("Other");
                continue;
            }
            if (!opts.includes(rawVal)) opts.push(rawVal);
        }
        return { opts, hasOther };
    };

    const questions = [];
    containers.forEach((container, idx) => {
        const paramsEl = container.hasAttribute("data-params")
            ? container
            : container.querySelector("[data-params]");
        const paramsRaw = paramsEl ? paramsEl.getAttribute("data-params") : "";
        const paramsMeta = parseDataParams(paramsRaw);

        // Skip non-question Google Forms layout cards (section headers, page breaks, images, videos)
        if ([6, 8, 11, 12].includes(paramsMeta.typeCode)) {
            return;
        }

        // Title extraction
        const headingEl = container.querySelector(
            '[role="heading"], [data-question-title], legend, .M7eMe'
        );
        let rawTitle = headingEl ? clean(headingEl.innerText || headingEl.textContent) : "";
        if (!rawTitle) {
            const labelEl = container.querySelector("label");
            rawTitle = labelEl ? clean(labelEl.innerText || labelEl.textContent) : "";
        }
        const title = stripRequiredMarker(rawTitle) || `Untitled Question ${idx + 1}`;

        // Description / helper text
        const descEl = container.querySelector('[data-question-description], .gubaDc, .M4DNQ');
        let description = descEl ? clean(descEl.innerText) : "";
        if (description === title || description === rawTitle) description = "";

        // Required detection
        const reqAria = container.querySelector('[aria-label*="Required" i]');
        const reqControl = container.querySelector('[aria-required="true"], [required]');
        const reqAttr = container.getAttribute("data-required") === "true";
        const hasStar = Boolean(container.querySelector(".vnumgf")) || /\*\s*$/.test(rawTitle);
        const required = Boolean(reqAria || reqControl || reqAttr || hasStar);

        // Control detection
        const radioGroups = [...container.querySelectorAll('[role="radiogroup"]')].filter(isVisible);
        const checkboxGroups = [...container.querySelectorAll('[role="group"]')].filter(
            (g) => isVisible(g) && g.querySelectorAll('[role="checkbox"], input[type="checkbox"]').length > 0
        );
        const radios = [...container.querySelectorAll('[role="radio"], input[type="radio"]')].filter(isVisible);
        const checkboxes = [...container.querySelectorAll('[role="checkbox"], input[type="checkbox"]')].filter(isVisible);
        const listboxes = [...container.querySelectorAll('[role="listbox"]')].filter(isVisible);
        const selects = [...container.querySelectorAll("select")].filter(isVisible);
        const textareas = [...container.querySelectorAll('textarea, [role="textbox"][aria-multiline="true"]')].filter(isVisible);
        const fileInputs = [...container.querySelectorAll('input[type="file"]')];
        const fileButtons = [...container.querySelectorAll('[role="button"], button')].filter((b) =>
            /add file|upload/i.test(clean(b.innerText || b.getAttribute("aria-label")))
        );
        const dateInputs = [...container.querySelectorAll('input[type="date"], input[aria-label="Month" i], input[aria-label*="Day" i], input[aria-label="Year" i]')].filter(isVisible);
        const timeInputs = [...container.querySelectorAll('input[type="time"], input[aria-label="Hour" i], input[aria-label="Minute" i]')].filter(isVisible);
        const textInputs = [...container.querySelectorAll(
            'input[type="text"], input[type="email"], input[type="url"], input[type="number"], input[type="tel"], input:not([type]), [role="textbox"]:not([aria-multiline="true"])'
        )].filter((inp) => {
            if (!isVisible(inp)) return false;
            const aria = (inp.getAttribute("aria-label") || "").toLowerCase();
            if (["month", "day", "day of the month", "year", "hour", "minute", "other response"].includes(aria)) {
                return false;
            }
            return true;
        });

        let fieldType = "unknown";
        let options = [];
        const validation = {};
        const containerText = clean(container.innerText);

        // 1. File Upload
        if (
            fileInputs.length > 0 ||
            fileButtons.length > 0 ||
            paramsMeta.typeCode === 13 ||
            container.hasAttribute("data-file-upload") ||
            /add file|upload.*mb|sign in to upload/i.test(containerText)
        ) {
            fieldType = "file_upload";
            const maxFilesMatch = containerText.match(/up to (\d+) file/i);
            const maxSizeMatch = containerText.match(/(\d+\s*(?:MB|GB|KB))/i);
            validation.file_restrictions = {
                max_files: maxFilesMatch ? parseInt(maxFilesMatch[1], 10) : null,
                max_size: maxSizeMatch ? maxSizeMatch[1] : null,
                accept: fileInputs[0] ? (fileInputs[0].getAttribute("accept") || "") : "",
                requires_google_signin: /sign in/i.test(containerText),
            };
        }
        // 2. Multiple-choice grid (multiple radio rows)
        else if (
            radioGroups.length > 1 ||
            (container.querySelector("table") && radios.length > 0 && radioGroups.length >= 1) ||
            container.getAttribute("data-grid-type") === "radio"
        ) {
            fieldType = "multiple_choice_grid";
            const rows = [];
            let cols = [];
            const colHeaders = [...container.querySelectorAll('[role="columnheader"], th')].map((c) => clean(c.innerText)).filter(Boolean);

            if (radioGroups.length > 0) {
                radioGroups.forEach((rg, rIdx) => {
                    const rowLabel = clean(rg.getAttribute("aria-label") || `Row ${rIdx + 1}`);
                    if (!rows.includes(rowLabel)) rows.push(rowLabel);
                    if (cols.length === 0) {
                        const rowRadios = [...rg.querySelectorAll('[role="radio"], input[type="radio"]')];
                        cols = rowRadios
                            .map((r) => clean(r.getAttribute("data-value") || r.getAttribute("aria-label") || r.value))
                            .filter(Boolean);
                    }
                });
            }
            if (colHeaders.length > 0) cols = colHeaders;
            options = cols;
            validation.rows = rows;
            validation.columns = cols;
        }
        // 3. Checkbox grid (multiple checkbox rows)
        else if (
            checkboxGroups.length > 1 ||
            (container.querySelector("table") && checkboxes.length > 0) ||
            container.getAttribute("data-grid-type") === "checkbox"
        ) {
            fieldType = "checkbox_grid";
            const rows = [];
            let cols = [];
            const colHeaders = [...container.querySelectorAll('[role="columnheader"], th')].map((c) => clean(c.innerText)).filter(Boolean);

            checkboxGroups.forEach((cg, rIdx) => {
                const rowLabel = clean(cg.getAttribute("aria-label") || `Row ${rIdx + 1}`);
                if (!rows.includes(rowLabel)) rows.push(rowLabel);
                if (cols.length === 0) {
                    const rowCbs = [...cg.querySelectorAll('[role="checkbox"], input[type="checkbox"]')];
                    cols = rowCbs
                        .map((cb) => clean(cb.getAttribute("data-answer-value") || cb.getAttribute("data-value") || cb.getAttribute("aria-label") || cb.value))
                        .filter(Boolean);
                }
            });
            if (colHeaders.length > 0) cols = colHeaders;
            options = cols;
            validation.rows = rows;
            validation.columns = cols;
        }
        // 4. Date
        else if (dateInputs.length > 0 || paramsMeta.typeCode === 9) {
            fieldType = "date";
            const labels = dateInputs.map((d) => clean(d.getAttribute("aria-label") || d.type)).filter(Boolean);
            validation.parts = labels;
            validation.includes_year = labels.some((l) => /year|date/i.test(l));
        }
        // 5. Time
        else if (timeInputs.length > 0 || paramsMeta.typeCode === 10) {
            fieldType = "time";
            const labels = timeInputs.map((t) => clean(t.getAttribute("aria-label") || t.type)).filter(Boolean);
            validation.parts = labels;
        }
        // 6. Rating / Linear scale / Multiple choice
        else if (radioGroups.length === 1 || radios.length > 0) {
            const { opts, hasOther } = extractOptionTexts(radios);
            const numericOpts = opts.length >= 2 && opts.every((o) => /^\d+$/.test(o));
            const hasRatingSignal =
                paramsMeta.typeCode === 18 ||
                container.hasAttribute("data-rating") ||
                Boolean(container.querySelector('[aria-label*="star" i], [aria-label*="rating" i], [data-rating-scale]'));

            if (hasRatingSignal) {
                fieldType = "rating";
                options = opts;
                if (numericOpts) {
                    const nums = opts.map((n) => parseInt(n, 10));
                    validation.min = Math.min(...nums);
                    validation.max = Math.max(...nums);
                }
            } else if (
                paramsMeta.typeCode === 5 ||
                container.hasAttribute("data-linear-scale") ||
                (numericOpts && opts.length >= 3 && !hasOther)
            ) {
                fieldType = "linear_scale";
                options = opts;
                if (numericOpts) {
                    const nums = opts.map((n) => parseInt(n, 10));
                    validation.min = Math.min(...nums);
                    validation.max = Math.max(...nums);
                }
                const endpointEls = [...container.querySelectorAll('[data-scale-label], .g209c, .Z7i9Nd')];
                const endpoints = endpointEls.map((e) => clean(e.innerText)).filter(Boolean);
                if (endpoints.length >= 2) {
                    validation.low_label = endpoints[0];
                    validation.high_label = endpoints[endpoints.length - 1];
                }
            } else {
                fieldType = "multiple_choice";
                options = opts;
                if (hasOther) validation.has_other_option = true;
            }
        }
        // 7. Checkboxes
        else if (checkboxes.length > 0) {
            fieldType = "checkboxes";
            const { opts, hasOther } = extractOptionTexts(checkboxes);
            options = opts;
            if (hasOther) validation.has_other_option = true;
        }
        // 8. Dropdown
        else if (listboxes.length > 0 || selects.length > 0) {
            fieldType = "dropdown";
            if (selects.length > 0) {
                options = [...selects[0].querySelectorAll("option")]
                    .map((o) => clean(o.innerText || o.value))
                    .filter((txt) => txt && !/^choose$/i.test(txt) && !/^select/i.test(txt));
            } else {
                const rawOpts = [...listboxes[0].querySelectorAll('[role="option"]')];
                options = rawOpts
                    .map((o) => clean(o.getAttribute("data-value") || o.innerText))
                    .filter((txt) => txt && !/^choose$/i.test(txt));
                if (options.length === 0) {
                    validation.needs_dynamic_dropdown_open = true;
                }
            }
        }
        // 9. Paragraph
        else if (textareas.length > 0) {
            fieldType = "paragraph";
            const maxLen = textareas[0].getAttribute("maxlength");
            if (maxLen) validation.max_length = parseInt(maxLen, 10);
        }
        // 10. Short answer
        else if (textInputs.length > 0) {
            fieldType = "short_answer";
            const inp = textInputs[0];
            const inpType = (inp.getAttribute("type") || "text").toLowerCase();
            if (inpType !== "text") validation.input_type = inpType;
            const maxLen = inp.getAttribute("maxlength");
            if (maxLen) validation.max_length = parseInt(maxLen, 10);
        }

        // Native input name fallback for entry IDs (e.g. name="entry.123456")
        if (paramsMeta.entryIds.length === 0) {
            const namedInputs = container.querySelectorAll('[name^="entry."]');
            for (const ni of namedInputs) {
                const m = (ni.getAttribute("name") || "").match(/^entry\.(\d+)/);
                if (m && !paramsMeta.entryIds.includes(m[1])) {
                    paramsMeta.entryIds.push(m[1]);
                }
            }
        }

        // Detect conditional branching hint in data-params or DOM
        const hasBranchingHint = Boolean(paramsRaw && /go to section|\[null,\d{6,}\]/.test(paramsRaw));

        const attrQuestionId = container.getAttribute("data-question-id") || "";
        const stableId = paramsMeta.entryIds.length > 0
            ? `entry_${paramsMeta.entryIds[0]}`
            : (paramsMeta.itemId ? `item_${paramsMeta.itemId}` : attrQuestionId);

        const locatorMetadata = {
            dom_index: idx,
            data_item_id: paramsMeta.itemId,
            entry_ids: paramsMeta.entryIds,
            data_question_id: attrQuestionId || null,
            heading_text: title,
            role: container.getAttribute("role") || container.tagName.toLowerCase(),
            has_other_option: Boolean(validation.has_other_option),
        };

        questions.push({
            stable_id: stableId,
            title,
            field_type: fieldType,
            required,
            options,
            description,
            validation,
            locator_metadata: locatorMetadata,
            has_branching_hint: hasBranchingHint,
        });
    });

    // Identify Next and Submit buttons safely by accessible role/text
    const buttons = [...document.querySelectorAll('div[role="button"], button, input[type="submit"]')].filter(isVisible);
    const hasNext = buttons.some((b) => /^next$/i.test(clean(b.innerText || b.value || b.getAttribute("aria-label"))));
    const hasSubmit = buttons.some((b) => /^submit$/i.test(clean(b.innerText || b.value || b.getAttribute("aria-label"))));
    const hasValidationError = Boolean(
        document.querySelector('[role="alert"]') &&
        /this is a required question|must be|invalid/i.test(bodyText)
    );

    return {
        formTitle,
        formDescription,
        sectionTitle,
        pageUrl,
        hasRecaptcha,
        requiresLogin,
        isClosed,
        isNotFound,
        hasNext,
        hasSubmit,
        hasValidationError,
        questions,
    };
}
"""


@dataclass
class FormQuestion:
    """Represents a single detected Google Form question."""

    question_id: str
    title: str
    field_type: str
    required: bool = False
    options: list[str] = field(default_factory=list)
    description: str = ""
    section: int = 1
    section_title: str = ""
    validation: dict[str, Any] = field(default_factory=dict)
    locator_metadata: dict[str, Any] = field(default_factory=dict)
    conditional_info: dict[str, Any] = field(default_factory=dict)
    selector_hint: str = ""

    @property
    def section_index(self) -> int:
        """0-based section index preserved for backward compatibility."""
        return max(0, self.section - 1)

    def to_dict(self) -> dict[str, Any]:
        return {
            "question_id": self.question_id,
            "title": self.title,
            "type": self.field_type,
            "field_type": self.field_type,
            "required": self.required,
            "options": list(self.options),
            "description": self.description,
            "section": self.section,
            "section_title": self.section_title,
            "validation": dict(self.validation),
            "locator_metadata": dict(self.locator_metadata),
            "conditional_info": dict(self.conditional_info),
            "selector_hint": self.selector_hint,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FormQuestion:
        return cls(
            question_id=str(data.get("question_id", "")),
            title=str(data.get("title", "")),
            field_type=str(data.get("field_type") or data.get("type") or "unknown"),
            required=bool(data.get("required", False)),
            options=[str(o) for o in (data.get("options") or [])],
            description=str(data.get("description", "")),
            section=int(data.get("section") or (int(data.get("section_index", 0)) + 1)),
            section_title=str(data.get("section_title", "")),
            validation=dict(data.get("validation") or {}),
            locator_metadata=dict(data.get("locator_metadata") or {}),
            conditional_info=dict(data.get("conditional_info") or {}),
            selector_hint=str(data.get("selector_hint", "")),
        )


@dataclass
class FormSchema:
    """Complete inspected structure of a Google Form."""

    form_url: str
    form_title: str = ""
    description: str = ""
    analysis_status: str = "completed"  # completed | partial | blocked | failed
    questions: list[FormQuestion] = field(default_factory=list)
    total_sections: int = 1
    sections: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    requires_login: bool = False
    has_captcha: bool = False
    duration_ms: int = 0
    diagnostic_screenshot: str | None = None
    error_message: str = ""
    conditional_branches: list[dict[str, Any]] = field(default_factory=list)

    @property
    def total_questions(self) -> int:
        return len(self.questions)

    @property
    def required_count(self) -> int:
        return sum(1 for q in self.questions if q.required)

    @property
    def optional_count(self) -> int:
        return sum(1 for q in self.questions if not q.required)

    def type_distribution(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for q in self.questions:
            counts[q.field_type] = counts.get(q.field_type, 0) + 1
        return counts

    def to_dict(self) -> dict[str, Any]:
        return {
            "form_url": self.form_url,
            "form_title": self.form_title,
            "description": self.description,
            "analysis_status": self.analysis_status,
            "total_sections": self.total_sections,
            "total_questions": self.total_questions,
            "required_questions": self.required_count,
            "optional_questions": self.optional_count,
            "sections": list(self.sections),
            "questions": [q.to_dict() for q in self.questions],
            "warnings": list(self.warnings),
            "requires_login": self.requires_login,
            "has_captcha": self.has_captcha,
            "duration_ms": self.duration_ms,
            "diagnostic_screenshot": self.diagnostic_screenshot,
            "error_message": self.error_message,
            "conditional_branches": list(self.conditional_branches),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FormSchema:
        return cls(
            form_url=str(data.get("form_url", "")),
            form_title=str(data.get("form_title", "")),
            description=str(data.get("description", "")),
            analysis_status=str(data.get("analysis_status", "completed")),
            questions=[FormQuestion.from_dict(q) for q in (data.get("questions") or [])],
            total_sections=int(data.get("total_sections", 1)),
            sections=list(data.get("sections") or []),
            warnings=[str(w) for w in (data.get("warnings") or [])],
            requires_login=bool(data.get("requires_login", False)),
            has_captcha=bool(data.get("has_captcha", False)),
            duration_ms=int(data.get("duration_ms", 0)),
            diagnostic_screenshot=data.get("diagnostic_screenshot"),
            error_message=str(data.get("error_message", "")),
            conditional_branches=list(data.get("conditional_branches") or []),
        )


class FormAnalyzer:
    """Inspects live Google Forms (or controlled HTML fixtures) using Playwright."""

    def __init__(
        self,
        browser_manager: BrowserManager | None = None,
        max_sections: int = 20,
    ) -> None:
        self.browser_manager = browser_manager or BrowserManager()
        self.max_sections = max_sections

    def analyze(
        self,
        form_url: str,
        on_progress: Callable[[str, float], None] | None = None,
        allow_local_fixture: bool = False,
    ) -> FormSchema:
        """Open the target Google Form in Playwright and extract its complete accessible schema."""
        started_at = time.perf_counter()
        target_url = self._validate_target_url(form_url, allow_local_fixture=allow_local_fixture)

        def notify(message: str, pct: float) -> None:
            if on_progress is not None:
                on_progress(message, pct)

        notify("Launching Playwright browser...", 0.1)
        page = None
        own_browser = True

        try:
            self.browser_manager.start()
            page = self.browser_manager.new_page()

            notify("Loading target form...", 0.25)
            nav = self.browser_manager.navigate_safely(page, target_url)
            if not nav.success:
                screenshot = self.browser_manager.capture_screenshot(page, prefix="nav_error")
                elapsed = int((time.perf_counter() - started_at) * 1000)
                return FormSchema(
                    form_url=target_url,
                    analysis_status="failed",
                    duration_ms=elapsed,
                    diagnostic_screenshot=str(screenshot) if screenshot else None,
                    error_message=nav.error_message or "Failed to load the Google Form URL.",
                    warnings=[
                        "Verify that the URL is reachable and publicly accessible without VPN/firewall blocks."
                    ],
                )

            schema = self.extract_from_page(
                page=page,
                form_url=target_url,
                on_progress=on_progress,
            )
            schema.duration_ms = int((time.perf_counter() - started_at) * 1000)
            logger.info(
                "Analyzed form '%s' (%s): %d questions across %d section(s) in %d ms.",
                schema.form_title or target_url,
                schema.analysis_status,
                schema.total_questions,
                schema.total_sections,
                schema.duration_ms,
            )
            return schema
        except Exception as exc:
            logger.exception("Unexpected error analyzing form %s", target_url)
            screenshot = self.browser_manager.capture_screenshot(page, prefix="analysis_error")
            elapsed = int((time.perf_counter() - started_at) * 1000)
            return FormSchema(
                form_url=target_url,
                analysis_status="failed",
                duration_ms=elapsed,
                diagnostic_screenshot=str(screenshot) if screenshot else None,
                error_message=f"Form analysis failed: {exc}",
                warnings=["Check Playwright browser installation and network connectivity."],
            )
        finally:
            if own_browser:
                self.browser_manager.stop()

    def extract_from_page(
        self,
        page: Any,
        form_url: str,
        on_progress: Callable[[str, float], None] | None = None,
    ) -> FormSchema:
        """Inspect an already-loaded Playwright `page`, traversing accessible sections safely."""

        def notify(message: str, pct: float) -> None:
            if on_progress is not None:
                on_progress(message, pct)

        all_questions: list[FormQuestion] = []
        sections_meta: list[dict[str, Any]] = []
        warnings: list[str] = []
        conditional_branches: list[dict[str, Any]] = []
        seen_signatures: set[str] = set()

        form_title = ""
        form_description = ""
        requires_login = False
        has_captcha = False
        analysis_status = "completed"
        error_message = ""
        diagnostic_screenshot: str | None = None

        for section_num in range(1, self.max_sections + 1):
            notify(f"Inspecting Section {section_num}...", min(0.85, 0.3 + section_num * 0.1))
            self._wait_for_form_surface(page)
            snapshot = page.evaluate(_DOM_EXTRACT_SCRIPT)

            if not form_title and snapshot.get("formTitle"):
                form_title = str(snapshot["formTitle"])
            if not form_description and snapshot.get("formDescription"):
                form_description = str(snapshot["formDescription"])

            # Safety / access gates
            if snapshot.get("hasRecaptcha"):
                has_captcha = True
                analysis_status = "blocked"
                error_message = (
                    "CAPTCHA challenge detected on the form. "
                    "Automated analysis stopped safely without attempting to bypass verification."
                )
                shot = self.browser_manager.capture_screenshot(page, prefix="captcha_blocked")
                diagnostic_screenshot = str(shot) if shot else None
                warnings.append(error_message)
                break

            if snapshot.get("requiresLogin"):
                requires_login = True
                analysis_status = "blocked"
                error_message = (
                    "This Google Form requires sign-in or organization permission. "
                    "Enable public responder access ('Anyone with the link') to inspect it."
                )
                shot = self.browser_manager.capture_screenshot(page, prefix="login_required")
                diagnostic_screenshot = str(shot) if shot else None
                warnings.append(error_message)
                break

            if snapshot.get("isClosed"):
                analysis_status = "blocked"
                error_message = "This Google Form is closed and no longer accepting responses."
                shot = self.browser_manager.capture_screenshot(page, prefix="form_closed")
                diagnostic_screenshot = str(shot) if shot else None
                warnings.append(error_message)
                break

            if snapshot.get("isNotFound"):
                analysis_status = "failed"
                error_message = "Form not found or link has expired (deleted/unavailable Google Form)."
                shot = self.browser_manager.capture_screenshot(page, prefix="form_not_found")
                diagnostic_screenshot = str(shot) if shot else None
                warnings.append(error_message)
                break

            raw_questions = snapshot.get("questions", [])
            section_title = str(snapshot.get("sectionTitle") or f"Section {section_num}")

            # Dynamically resolve custom Google Forms dropdown options if hidden before click
            self._populate_dynamic_dropdowns(page, raw_questions)

            section_added = 0
            section_sig_parts: list[str] = []

            for raw_q in raw_questions:
                title = str(raw_q.get("title") or "").strip()
                field_type = str(raw_q.get("field_type") or "unknown")
                locator_meta = dict(raw_q.get("locator_metadata") or {})
                entry_ids = locator_meta.get("entry_ids") or []
                stable_id = str(raw_q.get("stable_id") or "").strip()

                dedup_key = self._build_dedup_key(
                    stable_id=stable_id,
                    title=title,
                    field_type=field_type,
                    options=raw_q.get("options") or [],
                )
                section_sig_parts.append(dedup_key)

                if dedup_key in seen_signatures:
                    continue
                seen_signatures.add(dedup_key)

                q_index = len(all_questions) + 1
                question_id = stable_id or f"q{q_index}"
                # Ensure unique question_id even if two questions share an unexpected stable_id
                existing_ids = {q.question_id for q in all_questions}
                if question_id in existing_ids:
                    question_id = f"{question_id}_{q_index}"

                locator_meta["section"] = section_num
                locator_meta["section_title"] = section_title
                selector_hint = self._build_selector_hint(title=title, locator_meta=locator_meta)

                validation_meta = dict(raw_q.get("validation") or {})
                if field_type == "file_upload":
                    restrictions = validation_meta.get("file_restrictions") or {}
                    warnings.append(
                        f"Question '{title}' is a File Upload field "
                        f"(sign-in required: {restrictions.get('requires_google_signin', True)})."
                    )

                conditional_info: dict[str, Any] = {}
                if raw_q.get("has_branching_hint"):
                    conditional_info = {
                        "may_branch_sections": True,
                        "status": "undiscovered_without_submission",
                    }
                    conditional_branches.append(
                        {
                            "section": section_num,
                            "question_id": question_id,
                            "question_title": title,
                            "options": list(raw_q.get("options") or []),
                            "note": "Question may route to conditional sections depending on the selected answer.",
                        }
                    )

                all_questions.append(
                    FormQuestion(
                        question_id=question_id,
                        title=title,
                        field_type=field_type,
                        required=bool(raw_q.get("required", False)),
                        options=[str(o) for o in (raw_q.get("options") or [])],
                        description=str(raw_q.get("description") or ""),
                        section=section_num,
                        section_title=section_title,
                        validation=validation_meta,
                        locator_metadata=locator_meta,
                        conditional_info=conditional_info,
                        selector_hint=selector_hint,
                    )
                )
                section_added += 1

            has_next = bool(snapshot.get("hasNext"))
            has_submit = bool(snapshot.get("hasSubmit"))

            sections_meta.append(
                {
                    "section": section_num,
                    "title": section_title,
                    "question_count": section_added,
                    "has_next": has_next,
                    "has_submit": has_submit,
                }
            )

            if not has_next:
                break

            # Safely attempt advancing to the next section without inventing answers
            current_sig = "|".join(section_sig_parts)
            advanced, stop_reason = self._advance_to_next_section(page, previous_sig=current_sig)
            if not advanced:
                analysis_status = "partial" if all_questions else "blocked"
                warnings.append(stop_reason)
                conditional_branches.append(
                    {
                        "section": section_num,
                        "status": "blocked_by_required_or_branching",
                        "note": stop_reason,
                    }
                )
                break

        if not all_questions and analysis_status == "completed":
            analysis_status = "failed"
            error_message = (
                "No form questions could be detected on the loaded page. "
                "Ensure the URL points to a valid Google Form responder view (/viewform)."
            )
            shot = self.browser_manager.capture_screenshot(page, prefix="no_questions")
            diagnostic_screenshot = str(shot) if shot else None
            warnings.append(error_message)

        notify("Finalizing form schema...", 1.0)
        return FormSchema(
            form_url=form_url,
            form_title=form_title or "Untitled Form",
            description=form_description,
            analysis_status=analysis_status,
            questions=all_questions,
            total_sections=max(1, len(sections_meta)),
            sections=sections_meta,
            warnings=list(dict.fromkeys(warnings)),
            requires_login=requires_login,
            has_captcha=has_captcha,
            diagnostic_screenshot=diagnostic_screenshot,
            error_message=error_message,
            conditional_branches=conditional_branches,
        )

    @staticmethod
    def _validate_target_url(form_url: str, allow_local_fixture: bool = False) -> str:
        raw = (form_url or "").strip()
        if allow_local_fixture:
            parsed = urlparse(raw)
            if parsed.scheme == "file" or parsed.hostname in {"127.0.0.1", "localhost"}:
                return raw

        validation = validate_google_form_url(raw)
        if not validation.is_valid:
            raise ValueError(validation.message)
        return validation.normalized_value or raw

    @staticmethod
    def _wait_for_form_surface(page: Any) -> None:
        """Wait briefly for Google Forms question containers or access notices to render."""
        try:
            page.wait_for_selector(
                'div[role="listitem"], [data-question-id], [role="heading"][aria-level="1"], iframe[src*="recaptcha"]',
                timeout=6000,
            )
        except Exception:
            pass

    def _populate_dynamic_dropdowns(self, page: Any, raw_questions: list[dict[str, Any]]) -> None:
        """Open Google Forms custom `[role="listbox"]` menus to extract options safely."""
        for q in raw_questions:
            if q.get("field_type") != "dropdown":
                continue
            validation = q.get("validation") or {}
            if not validation.get("needs_dynamic_dropdown_open"):
                continue

            dom_index = int((q.get("locator_metadata") or {}).get("dom_index", 0))
            try:
                containers = page.locator('div[role="listitem"], [data-question-id], fieldset.question-item')
                container = containers.nth(dom_index)
                listbox = container.locator('[role="listbox"]').first
                if listbox.count() == 0:
                    continue

                listbox.click(timeout=3000)
                page.wait_for_timeout(250)

                # Google Forms may render popup options either inside the listbox or in a body-level menu
                opt_texts = page.evaluate(
                    """() => {
                        const clean = (t) => (t || "").replace(/\\s+/g, " ").trim();
                        const opts = [...document.querySelectorAll('[role="option"]')];
                        const vals = [];
                        for (const o of opts) {
                            const rect = o.getBoundingClientRect();
                            if (rect.width === 0 && rect.height === 0) continue;
                            const txt = clean(o.getAttribute("data-value") || o.innerText);
                            if (txt && !/^choose$/i.test(txt) && !vals.includes(txt)) {
                                vals.push(txt);
                            }
                        }
                        return vals;
                    }"""
                )
                if opt_texts:
                    q["options"] = opt_texts
                validation.pop("needs_dynamic_dropdown_open", None)
                page.keyboard.press("Escape")
                page.wait_for_timeout(150)
            except Exception as exc:
                logger.debug("Could not dynamically expand dropdown at index %d: %s", dom_index, exc)
                try:
                    page.keyboard.press("Escape")
                except Exception:
                    pass

    def _advance_to_next_section(self, page: Any, previous_sig: str) -> tuple[bool, str]:
        """Click the Next button safely and verify whether the form advanced to a new section."""
        try:
            next_btn = page.locator('div[role="button"], button').filter(
                has_text=re.compile(r"^\s*Next\s*$", re.IGNORECASE)
            ).first
            if next_btn.count() == 0 or not next_btn.is_visible():
                return False, "Next button is not visible."

            next_btn.click(timeout=8000)
            page.wait_for_timeout(500)

            after = page.evaluate(_DOM_EXTRACT_SCRIPT)
            after_sig = "|".join(
                self._build_dedup_key(
                    stable_id=str(q.get("stable_id") or ""),
                    title=str(q.get("title") or ""),
                    field_type=str(q.get("field_type") or ""),
                    options=q.get("options") or [],
                )
                for q in after.get("questions", [])
            )

            if after.get("hasValidationError") or after_sig == previous_sig:
                return (
                    False,
                    "Stopped multi-section traversal safely: required question(s) or conditional rules "
                    "on this section prevent advancing without submitting user answers.",
                )

            return True, ""
        except Exception as exc:
            return False, f"Could not advance to next section: {exc}"

    @staticmethod
    def _build_dedup_key(
        stable_id: str,
        title: str,
        field_type: str,
        options: list[Any],
    ) -> str:
        if stable_id:
            return f"id:{stable_id}"
        raw = f"{title.strip().lower()}|{field_type}|{'|'.join(str(o) for o in options)}"
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]
        return f"sig:{digest}"

    @staticmethod
    def _build_selector_hint(title: str, locator_meta: dict[str, Any]) -> str:
        entry_ids = locator_meta.get("entry_ids") or []
        if entry_ids:
            return f'[name="entry.{entry_ids[0]}"] | role=listitem[{title}]'
        if locator_meta.get("data_item_id"):
            return f'[data-params*="{locator_meta["data_item_id"]}"] | role=listitem[{title}]'
        return f'role=listitem[{title}]'
