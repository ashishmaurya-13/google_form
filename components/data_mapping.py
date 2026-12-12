"""Interactive 8-step Data Mapping, Record Validation, and Execution Preview page."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable

import pandas as pd
import streamlit as st

from components.spreadsheet_input import render_spreadsheet_input
from components.status_panel import (
    render_page_header,
    render_planned_feature_banner,
    render_status_badge,
)
from config.constants import (
    AutomationStatus,
    ConfidenceLevel,
    MappingStatus,
    RecordReadinessStatus,
    SourceType,
)
from config.settings import Settings
from core.database import DatabaseManager
from core.field_mapper import ExecutionPayload, FieldMapper, FieldMapping
from core.form_analyzer import FormSchema
from core.spreadsheet_reader import SpreadsheetData, SpreadsheetReader

_UNMAPPED_SENTINEL = "— Unmapped —"
_SKIP_SENTINEL = "— Skip (Optional) —"


def render_data_mapping_page(
    settings: Settings,
    db: DatabaseManager,
    navigate_cb: Callable[[str], None],
) -> None:
    """Render the complete 8-step Data Mapping & Record Validation workflow."""
    render_page_header(
        title="Data Mapping",
        subtitle="Match spreadsheet columns to inspected Google Form questions, normalize values, and validate records.",
    )

    reader = SpreadsheetReader(upload_dir=settings.upload_dir)
    reader.max_upload_size_mb = settings.max_upload_size_mb
    mapper = FieldMapper()

    # ------------------------------------------------------------------
    # STEP 1: Select an Analyzed Google Form (via Automation or Standalone Schema)
    # ------------------------------------------------------------------
    st.markdown("### Step 1 · Select Analyzed Google Form")
    automations = db.list_automations(limit=50)
    schemas = db.list_form_schemas(limit=50)

    if not automations and not schemas:
        st.info(
            "No analyzed Google Forms or saved automations found yet. "
            "Analyze a Google Form first or create a New Automation."
        )
        c_btn1, c_btn2 = st.columns(2)
        with c_btn1:
            if st.button("Go to Form Analysis", type="primary", use_container_width=True):
                navigate_cb("Form Analysis")
        with c_btn2:
            if st.button("Go to New Automation", use_container_width=True):
                navigate_cb("New Automation")
        return

    selected_auto, selected_schema_row, form_schema = _resolve_form_and_automation(
        db=db,
        automations=automations,
        schemas=schemas,
    )

    if form_schema is None or not form_schema.questions:
        st.warning(
            "The selected form has not been analyzed yet (no extracted questions found in SQLite). "
            "Run **Form Analysis** first so the mapping engine knows the form's questions and types."
        )
        if st.button("Analyze Form Now", type="primary"):
            navigate_cb("Form Analysis")
        return

    st.success(
        f"Form Schema Loaded: **{form_schema.form_title or 'Untitled Form'}** · "
        f"{form_schema.total_questions} question(s) across {form_schema.total_sections} section(s)."
    )

    # ------------------------------------------------------------------
    # STEP 2 & 3: Select / Upload Spreadsheet & Preview Data
    # ------------------------------------------------------------------
    st.markdown("---")
    st.markdown("### Step 2 & 3 · Spreadsheet Source & Preview")

    auto_id = selected_auto["id"] if selected_auto else None
    sheet_state_key = f"mapping_sheet_data_{auto_id or 'standalone'}"

    col_refresh, _ = st.columns([1, 3])
    with col_refresh:
        refresh_clicked = st.button("Refresh Spreadsheet", key="btn_refresh_sheet", use_container_width=True)

    spreadsheet_data: SpreadsheetData | None = st.session_state.get(sheet_state_key)
    if (spreadsheet_data is None or refresh_clicked) and selected_auto is not None:
        spreadsheet_data = _load_automation_spreadsheet(
            selected_auto=selected_auto,
            reader=reader,
            settings=settings,
        )
        if spreadsheet_data is not None:
            st.session_state[sheet_state_key] = spreadsheet_data

    with st.expander(
        "Upload or Switch Spreadsheet Source" if spreadsheet_data else "Upload Excel/CSV or Connect Google Sheet",
        expanded=(spreadsheet_data is None),
    ):
        uploaded_sheet = render_spreadsheet_input(reader=reader, key_prefix="mapping_input")
        if uploaded_sheet is not None:
            spreadsheet_data = uploaded_sheet
            st.session_state[sheet_state_key] = uploaded_sheet

    if spreadsheet_data is None:
        st.info("Upload an Excel/CSV file or fetch a Google Sheet above to begin automatic field mapping.")
        return

    if selected_auto is not None and selected_auto.get("sheet_names") != spreadsheet_data.sheet_names:
        # Allow worksheet switching for multi-sheet Excel files
        if len(spreadsheet_data.sheet_names) > 1 and spreadsheet_data.source_type == SourceType.EXCEL_UPLOAD.value:
            chosen_ws = st.selectbox(
                "Active Worksheet",
                options=spreadsheet_data.sheet_names,
                index=(
                    spreadsheet_data.sheet_names.index(spreadsheet_data.active_sheet)
                    if spreadsheet_data.active_sheet in spreadsheet_data.sheet_names
                    else 0
                ),
                key=f"mapping_ws_switch_{auto_id}",
            )
            if chosen_ws != spreadsheet_data.active_sheet:
                spreadsheet_data = reader.read_file(spreadsheet_data.source_reference, sheet_name=chosen_ws)
                st.session_state[sheet_state_key] = spreadsheet_data

    _render_spreadsheet_diagnostics(spreadsheet_data)

    # ------------------------------------------------------------------
    # STEP 4, 5 & 6: Auto-Map, Inspect Confidence, and Manually Edit
    # ------------------------------------------------------------------
    st.markdown("---")
    st.markdown("### Step 4–6 · Intelligent Field Mapping & Manual Overrides")

    map_state_key = f"mapping_objects_{auto_id or form_schema.form_url}"
    payload_state_key = f"mapping_payload_{auto_id or form_schema.form_url}"

    # Load saved mappings from SQLite on initial load if present
    if map_state_key not in st.session_state:
        if auto_id is not None:
            bundle = db.get_mapping_bundle(auto_id)
            if bundle and bundle.get("mappings"):
                st.session_state[map_state_key] = [
                    FieldMapping.from_dict(m) for m in bundle["mappings"]
                ]
                if bundle.get("validation_payload") and bundle["validation_payload"].get("records"):
                    st.session_state[payload_state_key] = ExecutionPayload.from_dict(
                        bundle["validation_payload"]
                    )
        if map_state_key not in st.session_state:
            st.session_state[map_state_key] = mapper.auto_map(
                columns=spreadsheet_data.columns,
                questions=form_schema.questions,
                sample_values=spreadsheet_data.sample_values_multi(),
                column_types=spreadsheet_data.column_types,
            )

    gemini_available = bool(os.getenv("GEMINI_API_KEY", "").strip())
    use_gemini = st.checkbox(
        "Enable optional Gemini API tie-breaker for ambiguous mappings",
        value=False,
        disabled=not gemini_available,
        help=(
            "Uses GEMINI_API_KEY environment variable when available."
            if gemini_available
            else "GEMINI_API_KEY is not configured; local multi-strategy matching is active."
        ),
    )

    tb1, tb2, tb3, tb4, tb5, tb6 = st.columns(6)
    with tb1:
        btn_automap = st.button("Auto Map Fields", type="primary", use_container_width=True)
    with tb2:
        btn_confirm_all = st.button("Confirm Suggested", use_container_width=True)
    with tb3:
        btn_reset = st.button("Reset Mapping", use_container_width=True)
    with tb4:
        btn_save = st.button("Save Mapping", use_container_width=True)
    with tb5:
        btn_validate = st.button("Validate All Records", use_container_width=True)
    with tb6:
        btn_exec_preview = st.button("Execution Preview", use_container_width=True)

    current_mappings: list[FieldMapping] = st.session_state[map_state_key]

    if btn_automap:
        current_mappings = mapper.auto_map(
            columns=spreadsheet_data.columns,
            questions=form_schema.questions,
            sample_values=spreadsheet_data.sample_values_multi(),
            column_types=spreadsheet_data.column_types,
            use_gemini=use_gemini,
        )
        st.session_state[map_state_key] = current_mappings
        st.session_state.pop(payload_state_key, None)
        st.success("Automatic multi-strategy field mapping completed.")

    if btn_confirm_all:
        current_mappings = mapper.confirm_all_mapped(current_mappings)
        st.session_state[map_state_key] = current_mappings
        st.session_state.pop(payload_state_key, None)
        st.success("Confirmed all suggested mappings.")

    if btn_reset:
        current_mappings = [
            FieldMapping(
                source_column="",
                question_id=q.question_id,
                question_title=q.title,
                field_type=q.field_type,
                required=q.required,
                confidence=0.0,
                confidence_level=ConfidenceLevel.LOW.value,
                strategy="unmatched",
                status=MappingStatus.UNMAPPED.value,
                locator_metadata=dict(q.locator_metadata),
            )
            for q in form_schema.questions
        ]
        st.session_state[map_state_key] = current_mappings
        st.session_state.pop(payload_state_key, None)
        st.info("Mappings cleared. Choose columns manually or click Auto Map Fields.")

    # Render editable mapping rows
    edited_mappings = _render_editable_mapping_rows(
        questions=form_schema.questions,
        mappings=current_mappings,
        columns=spreadsheet_data.columns,
        samples=spreadsheet_data.sample_values(),
        mapper=mapper,
    )
    st.session_state[map_state_key] = edited_mappings

    mapping_summary = mapper.summarize_mappings(edited_mappings)
    if mapping_summary["required_missing"] > 0:
        missing_titles = [
            m.question_title for m in edited_mappings if m.required and not m.source_column
        ]
        st.error(
            f"Missing required field mapping(s): {', '.join(f'**{t}**' for t in missing_titles)}"
        )

    # ------------------------------------------------------------------
    # STEP 7 & 8: Record Validation & Execution-Ready Payload
    # ------------------------------------------------------------------
    if btn_validate or btn_save or btn_exec_preview or (payload_state_key in st.session_state):
        target_auto_id = _ensure_automation_for_save(
            db=db,
            selected_auto=selected_auto,
            form_schema=form_schema,
            spreadsheet_data=spreadsheet_data,
            create_if_missing=btn_save,
        )
        payload = mapper.build_execution_payload(
            automation_id=target_auto_id if target_auto_id is not None else "draft_preview",
            form_schema=form_schema,
            spreadsheet_data=spreadsheet_data,
            mappings=edited_mappings,
            form_schema_id=selected_schema_row["id"] if selected_schema_row else None,
        )
        st.session_state[payload_state_key] = payload

        if btn_save and target_auto_id is not None:
            db.update_automation(
                target_auto_id,
                source_type=spreadsheet_data.source_type,
                source_reference=spreadsheet_data.source_reference,
                sheet_name=spreadsheet_data.active_sheet,
                total_records=spreadsheet_data.row_count,
                columns=spreadsheet_data.columns,
                spreadsheet_metadata=spreadsheet_data.metadata_summary(),
                status=AutomationStatus.READY.value,
            )
            db.save_field_mappings(
                automation_id=target_auto_id,
                mappings=[m.to_dict() for m in edited_mappings],
                schema_id=selected_schema_row["id"] if selected_schema_row else None,
                summary=payload.summary,
                validation_payload=payload.to_dict(),
            )
            st.success(
                f"Saved mapping configuration and validated {len(payload.records)} record(s) "
                f"to SQLite (Automation #{target_auto_id})."
            )

    payload_obj: ExecutionPayload | None = st.session_state.get(payload_state_key)

    st.markdown("---")
    st.markdown("### Step 7 & 8 · Summary Statistics & Record Readiness")
    _render_summary_metrics(mapping_summary=mapping_summary, payload=payload_obj, total_rows=spreadsheet_data.row_count)

    if payload_obj is not None:
        _render_record_validation_table(payload_obj, form_schema)

        if btn_exec_preview:
            st.session_state["show_execution_preview"] = True

        if st.session_state.get("show_execution_preview", False):
            st.markdown("---")
            st.markdown("### Execution-Ready Payload (Prompt 4 Ready)")
            st.caption(
                "Save your mapping first, then proceed to **Run Automation** to execute Preview or Real submissions."
            )
            if st.button("Proceed to Run Automation", type="primary", key="btn_go_run_auto"):
                navigate_cb("Run Automation")
            with st.expander("Inspect Structured ExecutionPayload JSON", expanded=True):
                st.json(payload_obj.to_dict(), expanded=False)


def _resolve_form_and_automation(
    db: DatabaseManager,
    automations: list[dict[str, Any]],
    schemas: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, FormSchema | None]:
    """Let the user choose an Automation or standalone inspected FormSchema."""
    options: list[tuple[str, int, str]] = []
    for a in automations:
        options.append(("auto", int(a["id"]), f"Automation #{a['id']} · {a['name']} ({a['total_records']} records)"))
    for s in schemas:
        if s.get("automation_id") is None:
            options.append(("schema", int(s["id"]), f"Analyzed Form #{s['id']} · {s.get('form_title') or s['form_url']} ({s.get('total_questions', len(s.get('questions', [])))} questions)"))

    if not options:
        return None, None, None

    active_id = st.session_state.get("active_automation_id")
    default_idx = next(
        (idx for idx, opt in enumerate(options) if opt[0] == "auto" and opt[1] == active_id),
        0,
    )
    selected_idx = st.selectbox(
        "Choose Automation or Analyzed Google Form",
        options=list(range(len(options))),
        index=default_idx,
        format_func=lambda idx: options[idx][2],
        key="mapping_target_selector",
    )
    kind, obj_id, _ = options[selected_idx]

    selected_auto = None
    schema_row = None
    if kind == "auto":
        selected_auto = db.get_automation(obj_id)
        if selected_auto:
            st.session_state["active_automation_id"] = selected_auto["id"]
            schema_row = db.get_form_schema(selected_auto["id"])
            if schema_row is None:
                schema_row = db.get_form_schema_by_url(selected_auto["form_url"])
    else:
        schema_row = next((s for s in schemas if int(s["id"]) == obj_id), None)

    if not schema_row:
        return selected_auto, None, None

    schema_dict = dict(schema_row.get("schema") or {})
    if not schema_dict.get("questions") and schema_row.get("questions"):
        schema_dict["questions"] = schema_row["questions"]
    schema_dict.setdefault("form_url", schema_row.get("form_url", ""))
    schema_dict.setdefault("form_title", schema_row.get("form_title", ""))
    return selected_auto, schema_row, FormSchema.from_dict(schema_dict)


def _load_automation_spreadsheet(
    selected_auto: dict[str, Any],
    reader: SpreadsheetReader,
    settings: Settings,
) -> SpreadsheetData | None:
    src_type = selected_auto.get("source_type", "")
    src_ref = selected_auto.get("source_reference", "")
    sheet_name = selected_auto.get("sheet_name") or None
    if src_type in {SourceType.EXCEL_UPLOAD.value, SourceType.CSV_UPLOAD.value}:
        path = Path(src_ref)
        if path.exists():
            try:
                return reader.read_file(path, sheet_name=sheet_name)
            except Exception as exc:
                st.warning(f"Unable to reload spreadsheet `{path.name}`: {exc}")
                return None
    elif src_type == SourceType.GOOGLE_SHEETS.value and src_ref:
        data, msg = reader.read_google_sheet(
            src_ref,
            sheet_name=sheet_name,
            credentials_path=settings.google_credentials_path,
        )
        if data is None:
            st.warning(f"Could not reload Google Sheet: {msg}")
        return data
    return None


def _render_spreadsheet_diagnostics(data: SpreadsheetData) -> None:
    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Valid Records", data.row_count)
    m2.metric("Columns", len(data.columns))
    m3.metric("Empty Rows Skipped", data.empty_row_count)
    m4.metric("Duplicate Rows", data.duplicate_row_count)
    m5.metric("Empty Cells", data.empty_cell_count)

    with st.expander("Spreadsheet Records Preview & Detected Column Types", expanded=False):
        preview_df = data.dataframe.head(10).copy()
        if len(data.row_numbers) >= len(preview_df):
            preview_df.insert(0, "Row #", data.row_numbers[: len(preview_df)])
        st.dataframe(preview_df, use_container_width=True, hide_index=True)

        type_rows = [
            {
                "Column": col,
                "Inferred Type": data.column_types.get(col, "text"),
                "Sample": data.sample_values().get(col, ""),
            }
            for col in data.columns
        ]
        st.dataframe(pd.DataFrame(type_rows), use_container_width=True, hide_index=True)


def _render_editable_mapping_rows(
    questions: list[Any],
    mappings: list[FieldMapping],
    columns: list[str],
    samples: dict[str, str],
    mapper: FieldMapper,
) -> list[FieldMapping]:
    """Render per-question mapping editor controls and apply manual updates."""
    m_by_qid = {m.question_id: m for m in mappings}
    updated_list: list[FieldMapping] = []

    col_options = [_UNMAPPED_SENTINEL, _SKIP_SENTINEL] + columns

    # Header bar
    h1, h2, h3, h4 = st.columns([3, 2.5, 1.5, 1.5])
    h1.caption("FORM QUESTION")
    h2.caption("MATCHED SPREADSHEET COLUMN")
    h3.caption("CONFIDENCE & STRATEGY")
    h4.caption("MAPPING STATUS")

    for q in questions:
        m = m_by_qid.get(q.question_id)
        if m is None:
            m = FieldMapping(
                source_column="",
                question_id=q.question_id,
                question_title=q.title,
                field_type=q.field_type,
                required=q.required,
                locator_metadata=dict(q.locator_metadata),
            )

        c1, c2, c3, c4 = st.columns([3, 2.5, 1.5, 1.5])
        with c1:
            req_tag = "Required" if q.required else "Optional"
            type_tag = q.field_type.replace("_", " ").title()
            st.markdown(f"**{q.title}**")
            st.caption(f"{type_tag} · {req_tag} · ID: `{q.question_id}`")

        with c2:
            if m.status == MappingStatus.SKIPPED_OPTIONAL.value:
                current_choice = _SKIP_SENTINEL
            elif m.source_column and m.source_column in columns:
                current_choice = m.source_column
            else:
                current_choice = _UNMAPPED_SENTINEL

            choice_idx = col_options.index(current_choice) if current_choice in col_options else 0
            chosen = st.selectbox(
                f"Map {q.question_id}",
                options=col_options,
                index=choice_idx,
                label_visibility="collapsed",
                key=f"map_sel_{q.question_id}",
            )
            if chosen != current_choice:
                if chosen == _SKIP_SENTINEL:
                    m = mapper.update_mapping([m], q.question_id, "", skip_optional=True)[0]
                elif chosen == _UNMAPPED_SENTINEL:
                    m = mapper.update_mapping([m], q.question_id, "", skip_optional=False)[0]
                else:
                    m = mapper.update_mapping([m], q.question_id, chosen, skip_optional=False)[0]

            if m.source_column and samples.get(m.source_column):
                st.caption(f"Sample: `{samples[m.source_column][:48]}`")

        with c3:
            tier_variant = (
                "healthy"
                if m.confidence_level == ConfidenceLevel.HIGH.value and m.source_column
                else "warning"
                if m.confidence_level == ConfidenceLevel.MEDIUM.value and m.source_column
                else "draft"
            )
            conf_pct = f"{int(round(m.confidence * 100))}%" if m.source_column else "0%"
            st.markdown(
                render_status_badge(f"{m.confidence_level} · {conf_pct}", tier_variant),
                unsafe_allow_html=True,
            )
            st.caption(f"Strategy: `{m.strategy}`")

        with c4:
            status_variant = (
                "completed"
                if m.status in {MappingStatus.AUTO_MAPPED.value, MappingStatus.MANUAL.value}
                else "warning"
                if m.status == MappingStatus.NEEDS_REVIEW.value
                else "draft"
                if m.status == MappingStatus.SKIPPED_OPTIONAL.value
                else "failed"
            )
            st.markdown(render_status_badge(m.status, status_variant), unsafe_allow_html=True)

        updated_list.append(m)

    return updated_list


def _ensure_automation_for_save(
    db: DatabaseManager,
    selected_auto: dict[str, Any] | None,
    form_schema: FormSchema,
    spreadsheet_data: SpreadsheetData,
    create_if_missing: bool,
) -> int | None:
    if selected_auto is not None:
        return int(selected_auto["id"])
    if not create_if_missing:
        return None
    new_id = db.create_automation(
        name=f"{form_schema.form_title or 'Google Form'} Mapping",
        form_url=form_schema.form_url,
        form_title=form_schema.form_title,
        source_type=spreadsheet_data.source_type,
        source_reference=spreadsheet_data.source_reference,
        sheet_name=spreadsheet_data.active_sheet,
        total_records=spreadsheet_data.row_count,
        columns=spreadsheet_data.columns,
        spreadsheet_metadata=spreadsheet_data.metadata_summary(),
        status=AutomationStatus.READY.value,
    )
    db.save_form_schema(
        automation_id=new_id,
        form_url=form_schema.form_url,
        form_title=form_schema.form_title,
        questions=[q.to_dict() for q in form_schema.questions],
        schema=form_schema.to_dict(),
    )
    st.session_state["active_automation_id"] = new_id
    return new_id


def _render_summary_metrics(
    mapping_summary: dict[str, int],
    payload: ExecutionPayload | None,
    total_rows: int,
) -> None:
    r1 = st.columns(4)
    r1[0].metric("Total Questions", mapping_summary["total_questions"])
    r1[1].metric("Mapped Questions", mapping_summary["mapped_questions"])
    r1[2].metric("Unmapped Questions", mapping_summary["unmapped_questions"])
    r1[3].metric(
        "Required Fields Missing",
        mapping_summary["required_missing"],
        delta_color="inverse",
    )

    r2 = st.columns(4)
    r2[0].metric("Total Spreadsheet Records", total_rows)
    if payload is not None:
        r2[1].metric("Ready Records", payload.summary.get("ready_records", 0))
        r2[2].metric("Records Requiring Review", payload.summary.get("needs_review_records", 0))
        r2[3].metric("Invalid Records", payload.summary.get("invalid_records", 0))
    else:
        r2[1].metric("Ready Records", "—")
        r2[2].metric("Records Requiring Review", "—")
        r2[3].metric("Invalid Records", "—")


def _render_record_validation_table(
    payload: ExecutionPayload,
    form_schema: FormSchema,
) -> None:
    st.markdown("##### Record-Level Validation Results")
    status_filter = st.selectbox(
        "Filter Records by Readiness Status",
        options=["ALL", "READY", "NEEDS_REVIEW", "INVALID", "SKIPPED"],
        key="mapping_record_status_filter",
    )

    filtered = [
        r
        for r in payload.records
        if status_filter == "ALL" or r.get("status") == status_filter
    ]
    if not filtered:
        st.info("No records match the selected status filter.")
        return

    rows_table = [
        {
            "Source Row": r["source_row"],
            "Readiness Status": r["status"],
            "Missing Required": ", ".join(r.get("missing_required", [])) or "—",
            "Invalid Fields": ", ".join(r.get("invalid_fields", [])) or "—",
            "Errors": "; ".join(r.get("errors", [])) or "—",
            "Warnings": "; ".join(r.get("warnings", [])) or "—",
        }
        for r in filtered
    ]
    st.dataframe(pd.DataFrame(rows_table), use_container_width=True, hide_index=True)

    q_titles = {q.question_id: q.title for q in form_schema.questions}
    with st.expander("Inspect Normalized Submission Answers (Top 10 Filtered Records)", expanded=False):
        for r in filtered[:10]:
            labeled_answers = {
                q_titles.get(qid, qid): val
                for qid, val in r.get("answers", {}).items()
            }
            st.markdown(f"**Row {r['source_row']}** — `{r['status']}`")
            st.json(labeled_answers, expanded=False)
