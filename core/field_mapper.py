"""Intelligent field-mapping, data normalization, and record-level validation engine."""

from __future__ import annotations

import datetime as dt
import difflib
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

import requests

from config.constants import (
    ConfidenceLevel,
    MappingStatus,
    RecordReadinessStatus,
)
from core.form_analyzer import FormQuestion, FormSchema
from core.spreadsheet_reader import SpreadsheetData
from services.logger import get_logger

logger = get_logger(__name__)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_VALID_RE = re.compile(r"^\+?[\d\s().-]{7,20}$")
_DATE_YMD_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")
_DATE_DMY_OR_MDY_RE = re.compile(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})$")
_TIME_24_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")
_TIME_12_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AaPp][Mm])$")

# Abbreviation expansions applied during label normalization
_ABBREVIATIONS: dict[str, str] = {
    "dob": "date of birth",
    "fname": "first name",
    "lname": "last name",
    "mname": "middle name",
    "tel": "telephone",
    "mob": "mobile",
    "ph": "phone",
    "dept": "department",
    "inst": "institution",
    "univ": "university",
    "org": "organization",
    "addr": "address",
    "qty": "quantity",
    "desc": "description",
    "msg": "message",
    "yrs": "years",
    "exp": "experience",
    "emp": "employee",
    "num": "number",
    "no": "number",
    "pct": "percentage",
    "cgpa": "grade",
    "gpa": "grade",
    "pincode": "postal code",
    "pin": "postal code",
    "zip": "postal code",
    "zipcode": "postal code",
    "e-mail": "email",
    "emailid": "email",
    "mailid": "email",
}

# Domain synonym clusters (canonical concept -> equivalent normalized phrases)
_SYNONYM_GROUPS: dict[str, set[str]] = {
    "full_name": {
        "name",
        "full name",
        "candidate name",
        "student name",
        "applicant name",
        "respondent name",
        "your name",
        "person name",
    },
    "first_name": {"first name", "given name", "forename"},
    "last_name": {"last name", "surname", "family name"},
    "email": {"email", "email address", "e mail", "email id", "mail id", "work email", "personal email"},
    "phone": {
        "phone",
        "phone number",
        "mobile",
        "mobile number",
        "contact",
        "contact number",
        "telephone",
        "telephone number",
        "cell",
        "cell number",
        "whatsapp",
        "whatsapp number",
    },
    "institution": {
        "college",
        "college name",
        "institution",
        "institution name",
        "university",
        "university name",
        "school",
        "school name",
        "institute",
        "organization",
        "company",
        "company name",
    },
    "department": {
        "department",
        "branch",
        "stream",
        "major",
        "specialization",
        "division",
        "faculty",
        "course",
    },
    "dob": {"date of birth", "dob", "birth date", "birthday"},
    "address": {
        "address",
        "residential address",
        "street address",
        "home address",
        "mailing address",
        "current address",
        "location",
    },
    "state": {"state", "province", "region", "territory"},
    "city": {"city", "town", "district"},
    "postal_code": {"postal code", "zip code", "pin code", "pincode", "zip"},
    "gender": {"gender", "sex"},
    "age": {"age", "years old"},
    "comments": {"comments", "comment", "feedback", "remarks", "notes", "message", "additional information"},
    "rating": {"rating", "satisfaction", "score", "stars", "review"},
    "resume": {"resume", "cv", "curriculum vitae", "attachment", "upload file"},
}

# Reverse lookup phrase -> canonical concept key
_PHRASE_TO_CONCEPT: dict[str, str] = {
    phrase: concept
    for concept, phrases in _SYNONYM_GROUPS.items()
    for phrase in phrases
}


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _clean_text(value: Any) -> str:
    """Safely convert a cell/input value to a trimmed string without NaN/None artifacts."""
    if value is None:
        return ""
    if isinstance(value, float):
        if value != value:  # NaN check
            return ""
        if value.is_integer():
            return str(int(value))
        return str(value)
    text = str(value).strip()
    if text.lower() in {"nan", "none", "nat", "null"}:
        return ""
    return text


def _confidence_tier(score: float) -> str:
    if score >= 0.80:
        return ConfidenceLevel.HIGH.value
    if score >= 0.55:
        return ConfidenceLevel.MEDIUM.value
    return ConfidenceLevel.LOW.value


@dataclass
class FieldMapping:
    """Represents a mapping between one Google Form question and a spreadsheet column."""

    source_column: str
    question_id: str
    question_title: str
    field_type: str = "short_answer"
    required: bool = False
    confidence: float = 0.0
    confidence_level: str = ConfidenceLevel.LOW.value
    strategy: str = "unmatched"
    status: str = MappingStatus.UNMAPPED.value
    transform_rule: str = "direct"
    is_confirmed: bool = False
    is_ambiguous: bool = False
    candidate_columns: list[dict[str, Any]] = field(default_factory=list)
    locator_metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_column": self.source_column,
            "column": self.source_column,  # Prompt 4 execution payload alias
            "question_id": self.question_id,
            "question_title": self.question_title,
            "field_type": self.field_type,
            "required": self.required,
            "confidence": round(float(self.confidence), 3),
            "confidence_level": self.confidence_level,
            "strategy": self.strategy,
            "status": self.status,
            "transform_rule": self.transform_rule,
            "is_confirmed": self.is_confirmed,
            "is_ambiguous": self.is_ambiguous,
            "candidate_columns": list(self.candidate_columns),
            "locator_metadata": dict(self.locator_metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FieldMapping:
        col = str(data.get("source_column") if "source_column" in data else data.get("column", ""))
        conf = float(data.get("confidence", 0.0))
        return cls(
            source_column=col,
            question_id=str(data.get("question_id", "")),
            question_title=str(data.get("question_title", "")),
            field_type=str(data.get("field_type", "short_answer")),
            required=bool(data.get("required", False)),
            confidence=conf,
            confidence_level=str(data.get("confidence_level") or _confidence_tier(conf)),
            strategy=str(data.get("strategy", "manual" if col else "unmatched")),
            status=str(
                data.get("status")
                or (MappingStatus.MANUAL.value if col else MappingStatus.UNMAPPED.value)
            ),
            transform_rule=str(data.get("transform_rule", "direct")),
            is_confirmed=bool(data.get("is_confirmed", False)),
            is_ambiguous=bool(data.get("is_ambiguous", False)),
            candidate_columns=list(data.get("candidate_columns") or []),
            locator_metadata=dict(data.get("locator_metadata") or {}),
        )


@dataclass
class RecordValidationResult:
    """Validation outcome for a single spreadsheet record."""

    source_row: int
    status: str = RecordReadinessStatus.READY.value
    answers: dict[str, Any] = field(default_factory=dict)
    raw_values: dict[str, str] = field(default_factory=dict)
    missing_required: list[str] = field(default_factory=list)
    invalid_fields: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_row": self.source_row,
            "status": self.status,
            "answers": dict(self.answers),
            "raw_values": dict(self.raw_values),
            "missing_required": list(self.missing_required),
            "invalid_fields": list(self.invalid_fields),
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RecordValidationResult:
        return cls(
            source_row=int(data.get("source_row", 0)),
            status=str(data.get("status", RecordReadinessStatus.INVALID.value)),
            answers=dict(data.get("answers") or {}),
            raw_values=dict(data.get("raw_values") or {}),
            missing_required=list(data.get("missing_required") or []),
            invalid_fields=list(data.get("invalid_fields") or []),
            errors=list(data.get("errors") or []),
            warnings=list(data.get("warnings") or []),
        )


@dataclass
class ExecutionPayload:
    """Structured execution-ready payload passed from Prompt 3 to Prompt 4/5."""

    automation_id: int | str
    form_url: str
    form_schema_id: int | str | None
    spreadsheet: dict[str, Any]
    mappings: list[dict[str, Any]]
    records: list[dict[str, Any]]
    summary: dict[str, Any] = field(default_factory=dict)
    generated_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "automation_id": self.automation_id,
            "form_url": self.form_url,
            "form_schema_id": self.form_schema_id,
            "generated_at": self.generated_at,
            "spreadsheet": dict(self.spreadsheet),
            "mappings": list(self.mappings),
            "records": list(self.records),
            "summary": dict(self.summary),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ExecutionPayload:
        return cls(
            automation_id=data.get("automation_id", ""),
            form_url=str(data.get("form_url", "")),
            form_schema_id=data.get("form_schema_id"),
            spreadsheet=dict(data.get("spreadsheet") or {}),
            mappings=list(data.get("mappings") or []),
            records=list(data.get("records") or []),
            summary=dict(data.get("summary") or {}),
            generated_at=str(data.get("generated_at") or _utc_now_iso()),
        )


class FieldMapper:
    """Multi-strategy column-to-question matcher, normalizer, and record validator."""

    MIN_AUTO_SCORE = 0.50
    AMBIGUITY_MARGIN = 0.05

    @staticmethod
    def normalize_label(label: str) -> str:
        """Normalize a column header or question title (case, camelCase, punctuation)."""
        raw = (label or "").strip()
        if not raw:
            return ""
        # Split camelCase tokens like fullName -> full Name
        spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", raw)
        # Replace separators and punctuation with spaces
        cleaned = re.sub(r"[^a-zA-Z0-9]+", " ", spaced).lower()
        return " ".join(cleaned.split())

    @classmethod
    def expand_abbreviations(cls, normalized: str) -> str:
        """Expand common column/question abbreviations in a normalized label."""
        tokens = normalized.split()
        expanded: list[str] = []
        for token in tokens:
            rep = _ABBREVIATIONS.get(token, token)
            expanded.extend(rep.split())
        return " ".join(expanded)

    @classmethod
    def _concept_for(cls, normalized: str, expanded: str) -> str | None:
        if normalized in _PHRASE_TO_CONCEPT:
            return _PHRASE_TO_CONCEPT[normalized]
        if expanded in _PHRASE_TO_CONCEPT:
            return _PHRASE_TO_CONCEPT[expanded]
        return None

    def score_pair(
        self,
        column: str,
        question: FormQuestion,
        sample_values: list[str] | None = None,
        column_type: str | None = None,
    ) -> tuple[float, str]:
        """Compute match confidence `[0.0, 1.0]` and matching strategy between one column and question."""
        col_raw = (column or "").strip()
        q_raw = (question.title or "").strip()
        if not col_raw or not q_raw:
            return 0.0, "unmatched"

        # 1. Exact match
        if col_raw == q_raw:
            return 1.0, "exact"

        # 2. Case-insensitive match
        if col_raw.lower() == q_raw.lower():
            return 0.97, "case_insensitive"

        col_norm = self.normalize_label(col_raw)
        q_norm = self.normalize_label(q_raw)

        # 3. Punctuation / whitespace / separator normalization
        if col_norm and col_norm == q_norm:
            return 0.94, "normalized"

        col_exp = self.expand_abbreviations(col_norm)
        q_exp = self.expand_abbreviations(q_norm)

        # 4. Abbreviation expansion match
        if col_exp and col_exp == q_exp:
            return 0.89, "abbreviation"

        # 5. Domain synonym dictionary match
        col_concept = self._concept_for(col_norm, col_exp)
        q_concept = self._concept_for(q_norm, q_exp)
        if col_concept and q_concept and col_concept == q_concept:
            return 0.86, "synonym"

        # Concept-level partial check (e.g., "Student Email" vs "Email Address")
        score = 0.0
        strategy = "semantic_similarity"

        if q_concept and any(tok in _SYNONYM_GROUPS[q_concept] for tok in col_exp.split()):
            score = max(score, 0.78)
            strategy = "synonym"
        elif col_concept and any(tok in _SYNONYM_GROUPS[col_concept] for tok in q_exp.split()):
            score = max(score, 0.78)
            strategy = "synonym"

        # 6. Token & sequence similarity
        col_tokens = set(col_exp.split())
        q_tokens = set(q_exp.split())
        jaccard = (len(col_tokens & q_tokens) / len(col_tokens | q_tokens)) if (col_tokens and q_tokens) else 0.0
        containment = (
            len(col_tokens & q_tokens) / min(len(col_tokens), len(q_tokens))
            if (col_tokens and q_tokens)
            else 0.0
        )
        seq_ratio = difflib.SequenceMatcher(None, col_exp, q_exp).ratio()

        semantic_score = 0.40 * jaccard + 0.30 * containment + 0.30 * seq_ratio
        if semantic_score > score:
            score = semantic_score
            strategy = "semantic_similarity"

        # Sample-value & question-type compatibility adjustment
        score += self._sample_compatibility_delta(
            question=question,
            q_norm=q_exp,
            samples=sample_values or [],
            column_type=column_type,
        )

        # Prevent unrelated cross-concept matches from scoring high accidentally
        if col_concept and q_concept and col_concept != q_concept:
            score = min(score, 0.30)

        clamped = round(max(0.0, min(0.99, score)), 3)
        return clamped, strategy

    @staticmethod
    def _sample_compatibility_delta(
        question: FormQuestion,
        q_norm: str,
        samples: list[str],
        column_type: str | None,
    ) -> float:
        """Adjust similarity score based on sample data values vs. question constraints."""
        clean_samples = [_clean_text(s) for s in samples if _clean_text(s)]
        if not clean_samples and not column_type:
            return 0.0

        delta = 0.0
        is_email_q = (
            question.validation.get("input_type") == "email"
            or "email" in q_norm
        )
        is_phone_q = any(k in q_norm for k in ("phone", "mobile", "contact", "telephone", "whatsapp"))

        if is_email_q:
            if column_type == "email" or any(_EMAIL_RE.match(s) for s in clean_samples):
                delta += 0.08
            elif column_type in {"date", "time", "integer"}:
                delta -= 0.25

        if is_phone_q:
            if column_type == "phone" or any(_PHONE_VALID_RE.match(s) for s in clean_samples):
                delta += 0.06
            elif column_type in {"email", "date"}:
                delta -= 0.20

        if question.field_type == "date":
            if column_type == "date":
                delta += 0.08
            elif column_type in {"email", "phone"}:
                delta -= 0.25

        if question.field_type == "time":
            if column_type == "time":
                delta += 0.08
            elif column_type in {"email", "phone"}:
                delta -= 0.25

        if question.field_type in {"multiple_choice", "dropdown"} and question.options and clean_samples:
            opt_lower = {o.strip().lower() for o in question.options}
            matches = sum(1 for s in clean_samples if s.lower() in opt_lower)
            if matches / len(clean_samples) >= 0.5:
                delta += 0.12

        if question.field_type in {"linear_scale", "rating"} and clean_samples:
            q_min = question.validation.get("min", 1)
            q_max = question.validation.get("max", 5)
            numeric_ok = sum(
                1 for s in clean_samples
                if re.match(r"^\d+$", s) and int(q_min) <= int(s) <= int(q_max)
            )
            if numeric_ok / len(clean_samples) >= 0.6:
                delta += 0.07

        return delta

    def auto_map(
        self,
        columns: list[str],
        questions: list[FormQuestion],
        sample_values: dict[str, list[str] | str] | None = None,
        column_types: dict[str, str] | None = None,
        use_gemini: bool = False,
        gemini_api_key: str | None = None,
    ) -> list[FieldMapping]:
        """Generate one-to-one column-to-question mappings with confidence tiers."""
        if not questions:
            return []

        norm_samples: dict[str, list[str]] = {}
        if sample_values:
            for col, val in sample_values.items():
                if isinstance(val, list):
                    norm_samples[col] = [str(v) for v in val]
                else:
                    norm_samples[col] = [str(val)] if str(val).strip() else []

        # Score every (question, column) pair
        question_candidates: dict[int, list[tuple[float, str, int]]] = {i: [] for i in range(len(questions))}
        all_pairs: list[tuple[float, int, int, str]] = []

        for q_idx, question in enumerate(questions):
            for c_idx, col in enumerate(columns):
                sc, strat = self.score_pair(
                    column=col,
                    question=question,
                    sample_values=norm_samples.get(col),
                    column_type=(column_types or {}).get(col),
                )
                question_candidates[q_idx].append((sc, strat, c_idx))
                if sc >= self.MIN_AUTO_SCORE:
                    all_pairs.append((sc, q_idx, c_idx, strat))

        # Sort candidates per question descending for UI suggestions
        for q_idx in question_candidates:
            question_candidates[q_idx].sort(key=lambda item: item[0], reverse=True)

        # Greedy 1-to-1 assignment by highest score
        all_pairs.sort(key=lambda item: item[0], reverse=True)
        assigned_q: dict[int, tuple[int, float, str]] = {}
        used_cols: set[int] = set()

        for sc, q_idx, c_idx, strat in all_pairs:
            if q_idx in assigned_q or c_idx in used_cols:
                continue
            assigned_q[q_idx] = (c_idx, sc, strat)
            used_cols.add(c_idx)

        # Optional Gemini tie-breaker for unmapped questions when explicitly enabled
        if use_gemini:
            self._apply_gemini_assist(
                questions=questions,
                columns=columns,
                assigned_q=assigned_q,
                used_cols=used_cols,
                norm_samples=norm_samples,
                api_key=gemini_api_key,
            )

        mappings: list[FieldMapping] = []
        for q_idx, question in enumerate(questions):
            top_cands = [
                {
                    "column": columns[c_idx],
                    "confidence": sc,
                    "strategy": strat,
                }
                for sc, strat, c_idx in question_candidates[q_idx][:3]
                if sc >= 0.30
            ]

            if q_idx in assigned_q:
                c_idx, sc, strat = assigned_q[q_idx]
                col_name = columns[c_idx]

                # Check if another unassigned/candidate column tied closely
                runner_ups = [
                    cand_sc
                    for cand_sc, _, cand_c_idx in question_candidates[q_idx]
                    if cand_c_idx != c_idx and cand_sc >= self.MIN_AUTO_SCORE
                ]
                is_ambiguous = bool(runner_ups and (sc - runner_ups[0]) <= self.AMBIGUITY_MARGIN)

                tier = _confidence_tier(sc)
                if is_ambiguous and tier == ConfidenceLevel.HIGH.value:
                    tier = ConfidenceLevel.MEDIUM.value

                status = (
                    MappingStatus.AUTO_MAPPED.value
                    if tier == ConfidenceLevel.HIGH.value and not is_ambiguous
                    else MappingStatus.NEEDS_REVIEW.value
                )
                if question.field_type in {"file_upload", "unknown"}:
                    status = MappingStatus.NEEDS_REVIEW.value

                mappings.append(
                    FieldMapping(
                        source_column=col_name,
                        question_id=question.question_id,
                        question_title=question.title,
                        field_type=question.field_type,
                        required=question.required,
                        confidence=sc,
                        confidence_level=tier,
                        strategy=strat,
                        status=status,
                        transform_rule=self._default_transform_for(question.field_type),
                        is_confirmed=(status == MappingStatus.AUTO_MAPPED.value),
                        is_ambiguous=is_ambiguous,
                        candidate_columns=top_cands,
                        locator_metadata=dict(question.locator_metadata),
                    )
                )
            else:
                mappings.append(
                    FieldMapping(
                        source_column="",
                        question_id=question.question_id,
                        question_title=question.title,
                        field_type=question.field_type,
                        required=question.required,
                        confidence=0.0,
                        confidence_level=ConfidenceLevel.LOW.value,
                        strategy="unmatched",
                        status=MappingStatus.UNMAPPED.value,
                        transform_rule=self._default_transform_for(question.field_type),
                        is_confirmed=False,
                        is_ambiguous=False,
                        candidate_columns=top_cands,
                        locator_metadata=dict(question.locator_metadata),
                    )
                )

        return mappings

    @staticmethod
    def _default_transform_for(field_type: str) -> str:
        if field_type == "date":
            return "normalize_date"
        if field_type == "time":
            return "normalize_time"
        if field_type == "checkboxes":
            return "split_list"
        return "direct"

    def _apply_gemini_assist(
        self,
        questions: list[FormQuestion],
        columns: list[str],
        assigned_q: dict[int, tuple[int, float, str]],
        used_cols: set[int],
        norm_samples: dict[str, list[str]],
        api_key: str | None = None,
    ) -> None:
        """Optionally resolve unmapped questions using Gemini API if an API key is available."""
        key = api_key or os.getenv("GEMINI_API_KEY", "").strip()
        if not key:
            return

        unmapped = [(idx, q) for idx, q in enumerate(questions) if idx not in assigned_q]
        available_cols = [(idx, col) for idx, col in enumerate(columns) if idx not in used_cols]
        if not unmapped or not available_cols:
            return

        prompt_payload = {
            "questions": [
                {"index": idx, "title": q.title, "type": q.field_type, "options": q.options[:8]}
                for idx, q in unmapped
            ],
            "available_columns": [
                {"column": col, "samples": norm_samples.get(col, [])[:3]}
                for _, col in available_cols
            ],
            "instruction": (
                "Return JSON mapping question index to exact column name only when confident. "
                'Format: {"matches": [{"index": 0, "column": "ColName", "confidence": 0.78}]}'
            ),
        }

        try:
            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                "gemini-2.0-flash:generateContent"
            )
            resp = requests.post(
                url,
                headers={"x-goog-api-key": key},
                json={
                    "contents": [{"parts": [{"text": json.dumps(prompt_payload)}]}],
                    "generationConfig": {"responseMimeType": "application/json"},
                },
                timeout=12,
            )
            if resp.status_code != 200:
                logger.warning("Gemini mapping assist returned HTTP %d.", resp.status_code)
                return

            body = resp.json()
            text = (
                body.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "{}")
            )
            parsed = json.loads(text)
            col_to_idx = {col: idx for idx, col in available_cols}
            for item in parsed.get("matches", []):
                q_idx = item.get("index")
                col_name = item.get("column")
                conf = float(item.get("confidence", 0.72))
                if (
                    isinstance(q_idx, int)
                    and q_idx not in assigned_q
                    and col_name in col_to_idx
                    and col_to_idx[col_name] not in used_cols
                    and conf >= self.MIN_AUTO_SCORE
                ):
                    c_idx = col_to_idx[col_name]
                    assigned_q[q_idx] = (c_idx, min(0.85, conf), "gemini_api")
                    used_cols.add(c_idx)
        except Exception as exc:
            logger.warning("Gemini optional mapping assist skipped (%s).", type(exc).__name__)

    # ------------------------------------------------------------------
    # Manual Mapping Updates & Summary
    # ------------------------------------------------------------------
    @staticmethod
    def update_mapping(
        mappings: list[FieldMapping],
        question_id: str,
        new_column: str,
        skip_optional: bool = False,
    ) -> list[FieldMapping]:
        """Update a single question's mapping safely (enforcing manual selection)."""
        updated: list[FieldMapping] = []
        for m in mappings:
            if m.question_id != question_id:
                updated.append(m)
                continue

            if skip_optional and not m.required:
                updated.append(
                    FieldMapping(
                        source_column="",
                        question_id=m.question_id,
                        question_title=m.question_title,
                        field_type=m.field_type,
                        required=m.required,
                        confidence=1.0,
                        confidence_level=ConfidenceLevel.HIGH.value,
                        strategy="manual_skip",
                        status=MappingStatus.SKIPPED_OPTIONAL.value,
                        transform_rule=m.transform_rule,
                        is_confirmed=True,
                        is_ambiguous=False,
                        candidate_columns=m.candidate_columns,
                        locator_metadata=m.locator_metadata,
                    )
                )
            elif not new_column:
                updated.append(
                    FieldMapping(
                        source_column="",
                        question_id=m.question_id,
                        question_title=m.question_title,
                        field_type=m.field_type,
                        required=m.required,
                        confidence=0.0,
                        confidence_level=ConfidenceLevel.LOW.value,
                        strategy="unmatched",
                        status=MappingStatus.UNMAPPED.value,
                        transform_rule=m.transform_rule,
                        is_confirmed=False,
                        is_ambiguous=False,
                        candidate_columns=m.candidate_columns,
                        locator_metadata=m.locator_metadata,
                    )
                )
            else:
                updated.append(
                    FieldMapping(
                        source_column=new_column,
                        question_id=m.question_id,
                        question_title=m.question_title,
                        field_type=m.field_type,
                        required=m.required,
                        confidence=1.0,
                        confidence_level=ConfidenceLevel.HIGH.value,
                        strategy="manual",
                        status=MappingStatus.MANUAL.value,
                        transform_rule=m.transform_rule,
                        is_confirmed=True,
                        is_ambiguous=False,
                        candidate_columns=m.candidate_columns,
                        locator_metadata=m.locator_metadata,
                    )
                )
        return updated

    @staticmethod
    def confirm_all_mapped(mappings: list[FieldMapping]) -> list[FieldMapping]:
        """Confirm all currently mapped NEEDS_REVIEW items after user inspection."""
        confirmed: list[FieldMapping] = []
        for m in mappings:
            if m.source_column and m.status == MappingStatus.NEEDS_REVIEW.value:
                confirmed.append(
                    FieldMapping(
                        source_column=m.source_column,
                        question_id=m.question_id,
                        question_title=m.question_title,
                        field_type=m.field_type,
                        required=m.required,
                        confidence=m.confidence,
                        confidence_level=m.confidence_level,
                        strategy=m.strategy,
                        status=MappingStatus.MANUAL.value,
                        transform_rule=m.transform_rule,
                        is_confirmed=True,
                        is_ambiguous=False,
                        candidate_columns=m.candidate_columns,
                        locator_metadata=m.locator_metadata,
                    )
                )
            else:
                confirmed.append(m)
        return confirmed

    @staticmethod
    def summarize_mappings(mappings: list[FieldMapping]) -> dict[str, int]:
        """Compute question mapping counts for the Streamlit summary bar."""
        total = len(mappings)
        mapped = sum(1 for m in mappings if bool(m.source_column))
        skipped = sum(1 for m in mappings if m.status == MappingStatus.SKIPPED_OPTIONAL.value)
        unmapped = total - mapped - skipped
        required_missing = sum(
            1 for m in mappings if m.required and not m.source_column
        )
        needs_review = sum(
            1 for m in mappings if m.status == MappingStatus.NEEDS_REVIEW.value
        )
        return {
            "total_questions": total,
            "mapped_questions": mapped,
            "skipped_optional": skipped,
            "unmapped_questions": unmapped,
            "required_missing": required_missing,
            "needs_review_mappings": needs_review,
        }

    # ------------------------------------------------------------------
    # Question-Type-Aware Data Normalization & Record Validation
    # ------------------------------------------------------------------
    def validate_records(
        self,
        questions: list[FormQuestion],
        mappings: list[FieldMapping],
        records: list[dict[str, Any]],
    ) -> list[RecordValidationResult]:
        """Validate and normalize every spreadsheet record against mapped question schemas."""
        q_by_id = {q.question_id: q for q in questions}
        m_by_qid = {m.question_id: m for m in mappings}

        results: list[RecordValidationResult] = []
        for idx, rec in enumerate(records, start=1):
            if "source_row" in rec and "values" in rec:
                source_row = int(rec["source_row"])
                row_values = dict(rec["values"])
            else:
                source_row = int(rec.get("source_row", idx + 1))
                row_values = dict(rec)

            results.append(
                self._validate_single_record(
                    source_row=source_row,
                    row_values=row_values,
                    questions=questions,
                    q_by_id=q_by_id,
                    m_by_qid=m_by_qid,
                )
            )
        return results

    def _validate_single_record(
        self,
        source_row: int,
        row_values: dict[str, Any],
        questions: list[FormQuestion],
        q_by_id: dict[str, FormQuestion],
        m_by_qid: dict[str, FieldMapping],
    ) -> RecordValidationResult:
        answers: dict[str, Any] = {}
        raw_values: dict[str, str] = {}
        missing_required: list[str] = []
        invalid_fields: list[str] = []
        errors: list[str] = []
        warnings: list[str] = []

        mapped_count = 0
        non_empty_mapped = 0

        for question in questions:
            qid = question.question_id
            mapping = m_by_qid.get(qid)
            source_col = mapping.source_column if mapping else ""
            is_skipped_opt = bool(mapping and mapping.status == MappingStatus.SKIPPED_OPTIONAL.value)

            if not source_col:
                if question.required:
                    missing_required.append(question.title)
                    errors.append(f"Required question '{question.title}' is not mapped to any column.")
                continue

            mapped_count += 1
            raw_val = _clean_text(row_values.get(source_col, ""))
            raw_values[qid] = raw_val

            if not raw_val:
                if question.required:
                    missing_required.append(question.title)
                    errors.append(f"Missing required value for '{question.title}' (column '{source_col}').")
                continue

            non_empty_mapped += 1
            norm_val, field_errors, field_warnings = self._normalize_and_validate_value(
                question=question,
                raw_value=raw_val,
            )

            if field_errors:
                invalid_fields.append(question.title)
                errors.extend(field_errors)
            if field_warnings:
                warnings.extend(field_warnings)

            if mapping and mapping.status == MappingStatus.NEEDS_REVIEW.value:
                warnings.append(
                    f"Mapping for '{question.title}' <- '{source_col}' has "
                    f"{mapping.confidence_level} confidence and needs review."
                )

            answers[qid] = norm_val

        # Determine record readiness status
        if mapped_count > 0 and non_empty_mapped == 0 and not missing_required:
            status = RecordReadinessStatus.SKIPPED.value
        elif missing_required or invalid_fields or errors:
            status = RecordReadinessStatus.INVALID.value
        elif warnings:
            status = RecordReadinessStatus.NEEDS_REVIEW.value
        else:
            status = RecordReadinessStatus.READY.value

        return RecordValidationResult(
            source_row=source_row,
            status=status,
            answers=answers,
            raw_values=raw_values,
            missing_required=missing_required,
            invalid_fields=invalid_fields,
            errors=errors,
            warnings=warnings,
        )

    def _normalize_and_validate_value(
        self,
        question: FormQuestion,
        raw_value: str,
    ) -> tuple[Any, list[str], list[str]]:
        """Normalize and validate one cell value according to `question.field_type`."""
        ftype = question.field_type
        title = question.title
        validation = question.validation or {}
        errors: list[str] = []
        warnings: list[str] = []

        if ftype == "short_answer":
            val = raw_value.strip()
            q_lower = title.lower()
            input_type = str(validation.get("input_type", "")).lower()

            if input_type == "email" or ("email" in q_lower and "name" not in q_lower):
                val = val.lower()
                if not _EMAIL_RE.match(val):
                    errors.append(f"'{title}': '{raw_value}' is not a valid email address.")
            elif input_type == "number":
                try:
                    float(val)
                except ValueError:
                    errors.append(f"'{title}': '{raw_value}' must be a numeric value.")
            elif any(k in q_lower for k in ("phone", "mobile", "contact number", "telephone")):
                digit_count = sum(c.isdigit() for c in val)
                if not _PHONE_VALID_RE.match(val) or digit_count < 7:
                    errors.append(f"'{title}': '{raw_value}' is not a valid phone number.")

            max_len = validation.get("max_length")
            if max_len and len(val) > int(max_len):
                errors.append(f"'{title}': length {len(val)} exceeds maximum {max_len}.")
            return val, errors, warnings

        if ftype == "paragraph":
            val = raw_value.strip()
            max_len = validation.get("max_length")
            if max_len and len(val) > int(max_len):
                errors.append(f"'{title}': length {len(val)} exceeds maximum {max_len}.")
            return val, errors, warnings

        if ftype in {"multiple_choice", "dropdown"}:
            val = raw_value.strip()
            if not question.options:
                return val, errors, warnings

            opt_lookup = {o.strip().lower(): o for o in question.options}
            matched = opt_lookup.get(val.lower())
            if matched is not None:
                return matched, errors, warnings

            if ftype == "multiple_choice" and validation.get("has_other_option"):
                warnings.append(
                    f"'{title}': '{val}' is not a preset choice; will be submitted via 'Other' option."
                )
                return val, errors, warnings

            errors.append(
                f"'{title}': '{val}' does not match available options ({', '.join(question.options[:6])})."
            )
            return val, errors, warnings

        if ftype == "checkboxes":
            selected = self._split_checkbox_values(raw_value, question.options)
            if not question.options:
                return selected, errors, warnings

            opt_lookup = {o.strip().lower(): o for o in question.options}
            has_other = bool(validation.get("has_other_option"))
            normalized_items: list[str] = []
            for item in selected:
                matched = opt_lookup.get(item.lower())
                if matched is not None:
                    normalized_items.append(matched)
                elif has_other:
                    normalized_items.append(item)
                    warnings.append(
                        f"'{title}': '{item}' is not a preset checkbox; will use 'Other'."
                    )
                else:
                    errors.append(
                        f"'{title}': option '{item}' is not valid. Allowed: {', '.join(question.options[:6])}."
                    )
            return normalized_items, errors, warnings

        if ftype == "date":
            norm_date, date_err, date_warn = self._normalize_date(raw_value, title)
            if date_err:
                errors.append(date_err)
            if date_warn:
                warnings.append(date_warn)
            return norm_date, errors, warnings

        if ftype == "time":
            norm_time, time_err = self._normalize_time(raw_value, title)
            if time_err:
                errors.append(time_err)
            return norm_time, errors, warnings

        if ftype in {"linear_scale", "rating"}:
            val = raw_value.strip()
            try:
                num = int(float(val)) if re.match(r"^-?\d+(?:\.0+)?$", val) else int(val)
            except ValueError:
                errors.append(f"'{title}': '{val}' must be an integer rating/scale value.")
                return val, errors, warnings

            q_min = validation.get("min")
            q_max = validation.get("max")
            if q_min is None and question.options and all(o.isdigit() for o in question.options):
                nums = [int(o) for o in question.options]
                q_min, q_max = min(nums), max(nums)

            if q_min is not None and q_max is not None:
                if not (int(q_min) <= num <= int(q_max)):
                    errors.append(
                        f"'{title}': value {num} is outside allowed range [{q_min}, {q_max}]."
                    )
            elif question.options and str(num) not in question.options:
                errors.append(f"'{title}': value {num} not in allowed choices {question.options}.")
            return str(num), errors, warnings

        if ftype == "multiple_choice_grid":
            return self._validate_mc_grid(raw_value, title, validation)

        if ftype == "checkbox_grid":
            return self._validate_cb_grid(raw_value, title, validation)

        if ftype == "file_upload":
            warnings.append(
                f"'{title}': file upload ('{raw_value}') requires manual or configured file handling."
            )
            return raw_value.strip(), errors, warnings

        # unknown / custom
        warnings.append(f"'{title}': unknown question type requires manual review before submission.")
        return raw_value.strip(), errors, warnings

    @staticmethod
    def _split_checkbox_values(raw_value: str, options: list[str]) -> list[str]:
        """Safely split delimited checkbox answers while respecting options containing commas."""
        cleaned = raw_value.strip()
        if not cleaned:
            return []

        opt_lower = {o.strip().lower() for o in options}
        if cleaned.lower() in opt_lower:
            return [cleaned]

        for delim in (";", "|", "\n"):
            if delim in cleaned:
                return [part.strip() for part in cleaned.split(delim) if part.strip()]

        if "," in cleaned:
            return [part.strip() for part in cleaned.split(",") if part.strip()]

        return [cleaned]

    @staticmethod
    def _normalize_date(raw_value: str, title: str) -> tuple[str, str | None, str | None]:
        """Normalize unambiguous dates to YYYY-MM-DD; flag ambiguous numeric dates without guessing."""
        val = raw_value.strip()

        # 1. YYYY-MM-DD or YYYY/MM/DD
        m_ymd = _DATE_YMD_RE.match(val)
        if m_ymd:
            y, m, d = int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3))
            try:
                parsed = dt.date(y, m, d)
                return parsed.isoformat(), None, None
            except ValueError:
                return val, f"'{title}': '{val}' is not a valid calendar date.", None

        # 2. Named month formats (unambiguous)
        for fmt in ("%d %b %Y", "%d-%b-%Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y"):
            try:
                parsed = dt.datetime.strptime(val, fmt).date()
                return parsed.isoformat(), None, None
            except ValueError:
                continue

        # 3. Numeric DD/MM/YYYY or MM/DD/YYYY
        m_dmy = _DATE_DMY_OR_MDY_RE.match(val)
        if m_dmy:
            p1, p2, y = int(m_dmy.group(1)), int(m_dmy.group(2)), int(m_dmy.group(3))
            if p1 > 12 and 1 <= p2 <= 12:
                try:
                    return dt.date(y, p2, p1).isoformat(), None, None
                except ValueError:
                    return val, f"'{title}': '{val}' is not a valid calendar date.", None
            if p2 > 12 and 1 <= p1 <= 12:
                try:
                    return dt.date(y, p1, p2).isoformat(), None, None
                except ValueError:
                    return val, f"'{title}': '{val}' is not a valid calendar date.", None
            if 1 <= p1 <= 12 and 1 <= p2 <= 12:
                if p1 == p2:
                    try:
                        return dt.date(y, p1, p2).isoformat(), None, None
                    except ValueError:
                        return val, f"'{title}': '{val}' is not a valid calendar date.", None
                return (
                    val,
                    None,
                    f"'{title}': date '{val}' is ambiguous (DD/MM vs MM/DD). Use YYYY-MM-DD or month name.",
                )
            return val, f"'{title}': '{val}' is not a valid calendar date.", None

        return val, f"'{title}': '{val}' is not a recognized date format.", None

    @staticmethod
    def _normalize_time(raw_value: str, title: str) -> tuple[str, str | None]:
        """Normalize valid 12h/24h time values into HH:MM."""
        val = raw_value.strip()
        m12 = _TIME_12_RE.match(val)
        if m12:
            hr, mn, ampm = int(m12.group(1)), int(m12.group(2)), m12.group(4).lower()
            if not (1 <= hr <= 12 and 0 <= mn <= 59):
                return val, f"'{title}': '{val}' is not a valid 12-hour time."
            if ampm == "pm" and hr != 12:
                hr += 12
            elif ampm == "am" and hr == 12:
                hr = 0
            return f"{hr:02d}:{mn:02d}", None

        m24 = _TIME_24_RE.match(val)
        if m24:
            hr, mn = int(m24.group(1)), int(m24.group(2))
            if not (0 <= hr <= 23 and 0 <= mn <= 59):
                return val, f"'{title}': '{val}' is not a valid 24-hour time."
            return f"{hr:02d}:{mn:02d}", None

        return val, f"'{title}': '{val}' is not a valid time (expected HH:MM or HH:MM AM/PM)."

    @staticmethod
    def _parse_grid_mapping(raw_value: str) -> dict[str, str] | None:
        val = raw_value.strip()
        if val.startswith("{"):
            try:
                loaded = json.loads(val)
                if isinstance(loaded, dict):
                    return {str(k).strip(): str(v).strip() for k, v in loaded.items()}
            except json.JSONDecodeError:
                return None

        if "=" in val or ":" in val:
            parsed: dict[str, str] = {}
            for pair in re.split(r"[;\n]+", val):
                pair = pair.strip()
                if not pair:
                    continue
                sep = "=" if "=" in pair else (":" if ":" in pair else "")
                if not sep:
                    return None
                k, v = pair.split(sep, 1)
                parsed[k.strip()] = v.strip()
            return parsed if parsed else None
        return None

    def _validate_mc_grid(
        self,
        raw_value: str,
        title: str,
        validation: dict[str, Any],
    ) -> tuple[Any, list[str], list[str]]:
        errors: list[str] = []
        warnings: list[str] = []
        rows = [str(r) for r in (validation.get("rows") or [])]
        cols = [str(c) for c in (validation.get("columns") or [])]
        col_lookup = {c.lower(): c for c in cols}
        row_lookup = {r.lower(): r for r in rows}

        parsed = self._parse_grid_mapping(raw_value)
        if parsed is None:
            errors.append(
                f"'{title}': grid answers must use JSON or 'Row=Column; Row2=Column2' format."
            )
            return raw_value, errors, warnings

        normalized: dict[str, str] = {}
        for rk, cv in parsed.items():
            target_row = row_lookup.get(rk.lower()) if row_lookup else rk
            if target_row is None:
                errors.append(f"'{title}': unknown grid row '{rk}'.")
                continue
            target_col = col_lookup.get(cv.lower()) if col_lookup else cv
            if target_col is None:
                errors.append(f"'{title}': invalid column '{cv}' for row '{rk}'.")
                continue
            normalized[target_row] = target_col
        return normalized, errors, warnings

    def _validate_cb_grid(
        self,
        raw_value: str,
        title: str,
        validation: dict[str, Any],
    ) -> tuple[Any, list[str], list[str]]:
        errors: list[str] = []
        warnings: list[str] = []
        rows = [str(r) for r in (validation.get("rows") or [])]
        cols = [str(c) for c in (validation.get("columns") or [])]
        col_lookup = {c.lower(): c for c in cols}
        row_lookup = {r.lower(): r for r in rows}

        parsed = self._parse_grid_mapping(raw_value)
        if parsed is None:
            errors.append(
                f"'{title}': checkbox grid answers must use JSON or 'Row=Col1|Col2' format."
            )
            return raw_value, errors, warnings

        normalized: dict[str, list[str]] = {}
        for rk, raw_cv in parsed.items():
            target_row = row_lookup.get(rk.lower()) if row_lookup else rk
            if target_row is None:
                errors.append(f"'{title}': unknown grid row '{rk}'.")
                continue
            items = [x.strip() for x in re.split(r"[|,]+", str(raw_cv)) if x.strip()]
            norm_cols: list[str] = []
            for item in items:
                target_col = col_lookup.get(item.lower()) if col_lookup else item
                if target_col is None:
                    errors.append(f"'{title}': invalid column '{item}' for row '{rk}'.")
                else:
                    norm_cols.append(target_col)
            normalized[target_row] = norm_cols
        return normalized, errors, warnings

    # ------------------------------------------------------------------
    # Execution-Ready Payload Builder (Prompt 3 -> Prompt 4/5 Contract)
    # ------------------------------------------------------------------
    def build_execution_payload(
        self,
        automation_id: int | str,
        form_schema: FormSchema,
        spreadsheet_data: SpreadsheetData,
        mappings: list[FieldMapping],
        form_schema_id: int | str | None = None,
    ) -> ExecutionPayload:
        """Validate all spreadsheet records and produce a Prompt 4/5 ExecutionPayload."""
        records = spreadsheet_data.to_records()
        validated_records = self.validate_records(
            questions=form_schema.questions,
            mappings=mappings,
            records=records,
        )

        ready_count = sum(1 for r in validated_records if r.status == RecordReadinessStatus.READY.value)
        review_count = sum(
            1 for r in validated_records if r.status == RecordReadinessStatus.NEEDS_REVIEW.value
        )
        invalid_count = sum(
            1 for r in validated_records if r.status == RecordReadinessStatus.INVALID.value
        )
        skipped_count = sum(
            1 for r in validated_records if r.status == RecordReadinessStatus.SKIPPED.value
        )

        mapping_summary = self.summarize_mappings(mappings)
        summary = {
            **mapping_summary,
            "total_records": len(validated_records),
            "ready_records": ready_count,
            "needs_review_records": review_count,
            "invalid_records": invalid_count,
            "skipped_records": skipped_count,
        }

        return ExecutionPayload(
            automation_id=automation_id,
            form_url=form_schema.form_url,
            form_schema_id=form_schema_id,
            spreadsheet={
                "source_type": spreadsheet_data.source_type,
                "source_reference": spreadsheet_data.source_reference,
                "active_sheet": spreadsheet_data.active_sheet,
                "total_records": len(validated_records),
                "ready_records": ready_count,
                "needs_review_records": review_count,
                "invalid_records": invalid_count,
                "skipped_records": skipped_count,
            },
            mappings=[m.to_dict() for m in mappings],
            records=[r.to_dict() for r in validated_records],
            summary=summary,
        )
