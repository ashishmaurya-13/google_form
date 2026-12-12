"""Smart Google Form Auto-Filler — Main Streamlit Application Entrypoint."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from components import (
    render_dashboard,
    render_data_mapping_page,
    render_execution_page,
    render_form_input,
    render_page_header,
    render_planned_feature_banner,
    render_sidebar,
    render_spreadsheet_input,
    render_status_badge,
)
from config.constants import (
    APP_NAME,
    APP_PHASE,
    NAV_PAGES,
    SUPPORTED_BROWSER_CHANNELS,
    SUPPORTED_BROWSER_ENGINES,
    SUPPORTED_LOG_LEVELS,
    AutomationStatus,
)
from config.settings import Settings, get_settings
from core.browser_manager import BrowserDiagnostics, BrowserManager
from core.database import DatabaseManager
from core.form_analyzer import FormAnalyzer, FormSchema
from core.spreadsheet_reader import SpreadsheetReader
from services.google_sheets import GoogleSheetsService
from services.logger import configure_logging, get_logger, read_recent_logs
from services.validation import validate_automation_name, validate_google_form_url

# Must be the first Streamlit command
st.set_page_config(
    page_title=APP_NAME,
    page_icon="⚡",
    layout="wide",
    initial_sidebar_state="expanded",
)


def _inject_saas_styles() -> None:
    """Apply clean, theme-adaptive SaaS styling for both light and dark modes."""
    st.markdown(
        """
        <style>
            .block-container {
                padding-top: 1.8rem;
                padding-bottom: 2.5rem;
                max-width: 1320px;
            }
            .saas-header {
                padding: 18px 22px;
                border-radius: 14px;
                border: 1px solid rgba(128, 128, 128, 0.22);
                background: linear-gradient(
                    135deg,
                    rgba(59, 130, 246, 0.08),
                    rgba(99, 102, 241, 0.04)
                );
                margin-bottom: 1.4rem;
                box-shadow: 0 2px 10px rgba(0, 0, 0, 0.04);
            }
            .saas-card {
                padding: 16px 18px;
                border-radius: 12px;
                border: 1px solid rgba(128, 128, 128, 0.2);
                background: rgba(128, 128, 128, 0.05);
                margin-bottom: 14px;
                box-shadow: 0 1px 6px rgba(0, 0, 0, 0.03);
            }
            .saas-sidebar-box {
                padding: 12px 14px;
                border-radius: 10px;
                border: 1px solid rgba(128, 128, 128, 0.2);
                background: rgba(128, 128, 128, 0.06);
            }
            .saas-card-row {
                display: flex;
                justify-content: space-between;
                align-items: center;
                gap: 10px;
            }
            .saas-card-label {
                font-weight: 600;
                font-size: 0.92rem;
            }
            .saas-card-meta {
                font-size: 0.8rem;
                opacity: 0.75;
                margin-top: 4px;
                word-break: break-word;
            }
            .saas-divider {
                border: none;
                border-top: 1px solid rgba(128, 128, 128, 0.18);
                margin: 12px 0;
            }
            div[data-testid="stMetric"] {
                padding: 14px 16px;
                border-radius: 12px;
                border: 1px solid rgba(128, 128, 128, 0.2);
                background: rgba(128, 128, 128, 0.04);
                box-shadow: 0 1px 4px rgba(0, 0, 0, 0.03);
            }
            .stTabs [data-baseweb="tab-list"] {
                gap: 8px;
            }
            .stTabs [data-baseweb="tab"] {
                border-radius: 8px 8px 0 0;
                padding: 8px 16px;
            }
        </style>
        """,
        unsafe_allow_html=True,
    )


def _navigate_to(page_name: str) -> None:
    """Queue safe programmatic navigation before rerunning."""
    if page_name in NAV_PAGES:
        st.session_state["pending_nav"] = page_name
        st.rerun()


def _load_runtime_context() -> tuple[Settings, DatabaseManager, BrowserManager, BrowserDiagnostics, GoogleSheetsService]:
    """Initialize settings (with DB overrides), database, browser diagnostics, and services."""
    settings = Settings.from_env()
    db = DatabaseManager(settings.database_path)
    persisted = db.get_all_settings()
    if persisted:
        settings.apply_overrides(persisted)

    configure_logging(log_file=settings.log_file, level=settings.log_level)

    browser_mgr = BrowserManager(
        browser_engine=settings.playwright_browser,
        headless=settings.playwright_headless,
        timeout_ms=settings.browser_timeout_ms,
        browser_channel=settings.playwright_channel,
        executable_path=settings.playwright_executable_path,
    )

    verify_now = bool(st.session_state.pop("trigger_browser_verify", False))
    if verify_now or "browser_diag_cache" not in st.session_state:
        st.session_state["browser_diag_cache"] = browser_mgr.check_status(verify_launch=verify_now)
    browser_diag: BrowserDiagnostics = st.session_state["browser_diag_cache"]

    sheets_service = GoogleSheetsService(credentials_path=settings.google_credentials_path)
    return settings, db, browser_mgr, browser_diag, sheets_service


def _render_new_automation_page(
    settings: Settings,
    db: DatabaseManager,
) -> None:
    """Render Page 2: New Automation creation and validation workflow."""
    render_page_header(
        title="New Automation",
        subtitle="Configure a Google Form target, attach your spreadsheet data source, and save to SQLite.",
    )

    reader = SpreadsheetReader(upload_dir=settings.upload_dir)
    reader.max_upload_size_mb = settings.max_upload_size_mb

    # Job Metadata
    st.markdown("#### Job Configuration")
    meta_c1, meta_c2, meta_c3 = st.columns([2, 1, 1])
    with meta_c1:
        automation_name = st.text_input(
            "Automation Name",
            key="new_auto_name",
            placeholder="e.g., Customer Onboarding Survey Batch #1",
        )
    with meta_c2:
        submission_delay = st.number_input(
            "Delay Between Submissions (sec)",
            min_value=0.0,
            max_value=60.0,
            value=float(settings.submission_delay_sec),
            step=0.5,
            key="new_auto_delay",
        )
    with meta_c3:
        headless_mode = st.checkbox(
            "Headless Browser",
            value=bool(settings.playwright_headless),
            key="new_auto_headless",
            help="Run browser invisibly in the background during automated execution.",
        )

    name_validation = validate_automation_name(automation_name)
    if automation_name.strip() and not name_validation.is_valid:
        st.error(name_validation.message)

    st.markdown("---")
    form_url, form_validation = render_form_input(key_prefix="new_auto")

    st.markdown("---")
    loaded_sheet = render_spreadsheet_input(reader=reader, key_prefix="new_auto")

    st.markdown("---")
    st.markdown("#### 3. Save Configuration")

    ready_to_save = (
        name_validation.is_valid
        and form_validation.is_valid
        and loaded_sheet is not None
        and (loaded_sheet.validation is None or loaded_sheet.validation.is_valid)
    )

    summary_col, action_col = st.columns([3, 1])
    with summary_col:
        checks = [
            f"Name: {'Ready' if name_validation.is_valid else 'Required'}",
            f"Form URL: {'Valid' if form_validation.is_valid else 'Required'}",
            f"Dataset: {f'{loaded_sheet.row_count} record(s)' if loaded_sheet else 'Required'}",
        ]
        st.caption(" · ".join(checks))

    with action_col:
        save_clicked = st.button(
            "Save Automation",
            type="primary",
            disabled=not ready_to_save,
            use_container_width=True,
        )

    if save_clicked and ready_to_save and loaded_sheet is not None:
        final_url = form_validation.normalized_value or form_url
        new_id = db.create_automation(
            name=name_validation.normalized_value or automation_name,
            form_url=final_url,
            source_type=loaded_sheet.source_type,
            source_reference=loaded_sheet.source_reference,
            total_records=loaded_sheet.row_count,
            sheet_name=loaded_sheet.active_sheet,
            columns=loaded_sheet.columns,
            spreadsheet_metadata=loaded_sheet.metadata_summary(),
            config={
                "submission_delay_sec": submission_delay,
                "headless": headless_mode,
                "browser_engine": settings.playwright_browser,
                "max_retries": settings.max_retries,
            },
            status=AutomationStatus.READY.value,
        )
        st.session_state["active_automation_id"] = new_id
        st.success(
            f"Saved automation **#{new_id} ({automation_name.strip()})** with "
            f"**{loaded_sheet.row_count}** record(s) to SQLite."
        )

        nav_c1, nav_c2, nav_c3 = st.columns(3)
        with nav_c1:
            if st.button("Inspect in Form Analysis", use_container_width=True):
                _navigate_to("Form Analysis")
        with nav_c2:
            if st.button("Preview Data Mapping", use_container_width=True):
                _navigate_to("Data Mapping")
        with nav_c3:
            if st.button("Return to Dashboard", use_container_width=True):
                _navigate_to("Dashboard")


def _select_automation_widget(
    db: DatabaseManager,
    key_prefix: str,
) -> dict[str, Any] | None:
    """Shared selector allowing users to pick a persisted automation from SQLite."""
    automations = db.list_automations(limit=50)
    if not automations:
        return None

    active_id = st.session_state.get("active_automation_id")
    ids = [a["id"] for a in automations]
    default_idx = ids.index(active_id) if active_id in ids else 0

    selected_id = st.selectbox(
        "Select Saved Automation",
        options=ids,
        index=default_idx,
        format_func=lambda aid: next(
            (
                f"#{a['id']} · {a['name']} ({a['total_records']} records · {a['status'].upper()})"
                for a in automations
                if a["id"] == aid
            ),
            str(aid),
        ),
        key=f"{key_prefix}_select_auto",
    )
    st.session_state["active_automation_id"] = selected_id
    return db.get_automation(selected_id)


def _load_saved_schema_for_view(
    db: DatabaseManager,
    selected: dict[str, Any] | None,
    form_url: str,
) -> FormSchema | None:
    """Retrieve a persisted FormSchema from SQLite matching the automation or URL."""
    record = None
    if selected and form_url.strip() == selected.get("form_url", "").strip():
        record = db.get_form_schema(selected["id"])
    if record is None and form_url.strip():
        record = db.get_form_schema_by_url(form_url.strip())
    if not record:
        return None

    schema_dict = dict(record.get("schema") or {})
    if not schema_dict.get("questions") and record.get("questions"):
        schema_dict["questions"] = record["questions"]
    schema_dict.setdefault("form_url", record.get("form_url", form_url))
    schema_dict.setdefault("form_title", record.get("form_title", ""))
    schema_dict.setdefault("analysis_status", record.get("analysis_status", "completed"))
    schema_dict.setdefault("total_sections", record.get("total_sections", 1))
    return FormSchema.from_dict(schema_dict)


def _render_form_analysis_page(
    db: DatabaseManager,
    browser_mgr: BrowserManager,
    browser_diag: BrowserDiagnostics,
) -> None:
    """Render Page 3: Real Playwright Google Form inspection & schema viewer."""
    render_page_header(
        title="Form Analysis",
        subtitle="Inspect live Google Form sections, question types, required fields, and choice options.",
    )

    selected = _select_automation_widget(db, "analysis")
    default_url = selected["form_url"] if selected else ""
    selected_auto_id = selected["id"] if selected else None
    if (
        "analysis_url_input" not in st.session_state
        or st.session_state.get("analysis_last_auto_id") != selected_auto_id
    ):
        st.session_state["analysis_last_auto_id"] = selected_auto_id
        st.session_state["analysis_url_input"] = default_url

    c1, c2 = st.columns([2, 1], gap="large")
    with c1:
        st.markdown("#### Target Google Form")
        custom_url = st.text_input(
            "Form URL to Inspect",
            key="analysis_url_input",
            placeholder="https://docs.google.com/forms/d/e/.../viewform",
        )
        check = validate_google_form_url(custom_url)
        if custom_url.strip():
            if check.is_valid:
                st.success(f"URL validated · Form ID: `{check.details.get('form_id', 'N/A')}`")
                for w in check.warnings:
                    st.warning(w)
            else:
                st.error(check.message)

    with c2:
        st.markdown("#### Inspector Controls")
        badge = render_status_badge(
            browser_diag.status.value,
            "healthy" if browser_diag.playwright_installed else "error",
        )
        st.markdown(
            f"""
            <div class="saas-card" style="margin-bottom:10px;">
                <div class="saas-card-row">
                    <span class="saas-card-label">Playwright ({browser_diag.browser_engine})</span>
                    {badge}
                </div>
                <div class="saas-card-meta">{browser_diag.message}</div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        # Load existing persisted schema if available
        active_schema: FormSchema | None = st.session_state.get("last_analyzed_schema")
        if active_schema is None or (custom_url.strip() and active_schema.form_url != custom_url.strip()):
            active_schema = _load_saved_schema_for_view(db, selected, custom_url)

        has_existing = active_schema is not None
        btn_col1, btn_col2 = st.columns(2)
        with btn_col1:
            analyze_clicked = st.button(
                "Re-analyze" if has_existing else "Analyze Google Form",
                type="primary",
                disabled=not check.is_valid,
                use_container_width=True,
                key="btn_analyze_form",
            )
        with btn_col2:
            clear_clicked = st.button(
                "Clear Analysis",
                disabled=not has_existing,
                use_container_width=True,
                key="btn_clear_analysis",
            )

    if clear_clicked:
        st.session_state.pop("last_analyzed_schema", None)
        target_auto_id = (
            selected["id"]
            if selected and custom_url.strip() == selected.get("form_url", "").strip()
            else None
        )
        db.delete_form_schema(automation_id=target_auto_id, form_url=custom_url.strip())
        st.info("Cleared stored analysis for this form.")
        st.rerun()

    if analyze_clicked and check.is_valid:
        normalized_url = check.normalized_value or custom_url.strip()
        progress_bar = st.progress(0.05, text="Starting Google Form analysis...")

        def _on_progress(msg: str, pct: float) -> None:
            progress_bar.progress(min(max(pct, 0.0), 1.0), text=msg)

        analyzer = FormAnalyzer(browser_manager=browser_mgr)
        result_schema = analyzer.analyze(normalized_url, on_progress=_on_progress)
        progress_bar.empty()

        st.session_state["last_analyzed_schema"] = result_schema

        target_auto_id = (
            selected["id"]
            if selected and custom_url.strip() == selected.get("form_url", "").strip()
            else None
        )
        schema_dict = result_schema.to_dict()
        # Preserve an existing valid schema if a transient error prevented extracting any questions
        if result_schema.questions or not has_existing:
            db.save_form_schema(
                automation_id=target_auto_id,
                form_url=normalized_url,
                form_title=result_schema.form_title,
                questions=schema_dict["questions"],
                schema=schema_dict,
            )
        active_schema = result_schema

    if active_schema is not None:
        _render_analyzed_schema_results(active_schema)
    else:
        st.info(
            "Enter a valid Google Form URL above and click **Analyze Google Form** "
            "to inspect its live DOM, sections, question types, options, and validation rules."
        )


def _render_analyzed_schema_results(schema: FormSchema) -> None:
    """Render structured inspection results, distribution, warnings, and per-question expanders."""
    st.markdown("---")

    status_variant = (
        "completed"
        if schema.analysis_status == "completed"
        else "warning"
        if schema.analysis_status == "partial"
        else "failed"
    )
    status_badge = render_status_badge(schema.analysis_status, status_variant)

    st.markdown(
        f"""
        <div class="saas-card">
            <div class="saas-card-row">
                <div>
                    <div style="font-size:1.15rem;font-weight:700;">{schema.form_title or 'Untitled Form'}</div>
                    <div class="saas-card-meta">Form URL: <code>{schema.form_url}</code></div>
                </div>
                <div style="text-align:right;">
                    {status_badge}
                    <div class="saas-card-meta">Inspected in {schema.duration_ms} ms</div>
                </div>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    if schema.error_message:
        st.error(schema.error_message)
        if schema.requires_login:
            st.info(
                "Recovery: Open the Google Form settings, disable 'Restrict to users in organization' "
                "and 'Limit to 1 response' (or file upload sign-in requirements), then click Re-analyze."
            )
        elif schema.has_captcha:
            st.info(
                "Recovery: Google detected automated traffic and presented a CAPTCHA. "
                "Wait a few minutes or disable headless mode in Settings before retrying."
            )

    if schema.diagnostic_screenshot and Path(schema.diagnostic_screenshot).exists():
        with st.expander("Diagnostic Screenshot", expanded=False):
            st.image(schema.diagnostic_screenshot, use_container_width=True)

    # Metrics Row
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Total Sections", schema.total_sections)
    m2.metric("Total Questions", schema.total_questions)
    m3.metric("Required Questions", schema.required_count)
    m4.metric("Optional Questions", schema.optional_count)

    # Warnings
    if schema.warnings:
        st.markdown("##### Warnings & Unsupported / Conditional Notices")
        for warn in schema.warnings:
            st.warning(warn)

    # Type Distribution + Section Summary
    if schema.questions:
        dist_col, sec_col = st.columns(2, gap="large")
        with dist_col:
            st.markdown("##### Question Type Distribution")
            dist = schema.type_distribution()
            dist_df = pd.DataFrame(
                [
                    {"Question Type": k.replace("_", " ").title(), "Count": v}
                    for k, v in dist.items()
                ]
            )
            st.dataframe(dist_df, use_container_width=True, hide_index=True)

        with sec_col:
            st.markdown("##### Section Traversal Summary")
            if schema.sections:
                sec_df = pd.DataFrame(
                    [
                        {
                            "Section": s.get("section", 1),
                            "Title": s.get("title", ""),
                            "Questions": s.get("question_count", 0),
                            "Next": "Yes" if s.get("has_next") else "No",
                            "Submit": "Yes" if s.get("has_submit") else "No",
                        }
                        for s in schema.sections
                    ]
                )
                st.dataframe(sec_df, use_container_width=True, hide_index=True)

        # Expandable Question-by-Question Inspection
        st.markdown("##### Question-by-Question Schema")
        sec_filter_opts = ["All Sections"] + [
            f"Section {s}" for s in sorted({q.section for q in schema.questions})
        ]
        selected_sec_filter = st.selectbox(
            "Filter by Section",
            options=sec_filter_opts,
            key="analysis_section_filter",
        )

        filtered_questions = [
            q
            for q in schema.questions
            if selected_sec_filter == "All Sections"
            or f"Section {q.section}" == selected_sec_filter
        ]

        for idx, q in enumerate(filtered_questions, start=1):
            req_text = "Required" if q.required else "Optional"
            type_label = q.field_type.replace("_", " ").title()
            header = f"{idx}. {q.title}  —  [{type_label}] · [{req_text}] · Section {q.section}"
            with st.expander(header, expanded=(idx <= 3)):
                b1, b2 = st.columns([3, 1])
                with b1:
                    st.markdown(f"**Question ID:** `{q.question_id}`")
                    st.markdown(
                        f"**Section:** {q.section} ({q.section_title or f'Section {q.section}'})"
                    )
                    if q.description:
                        st.caption(f"Description: {q.description}")
                with b2:
                    req_badge = render_status_badge(
                        "Required" if q.required else "Optional",
                        "warning" if q.required else "draft",
                    )
                    type_badge = render_status_badge(type_label, "active")
                    st.markdown(f"{type_badge} {req_badge}", unsafe_allow_html=True)

                if q.options:
                    st.markdown(f"**Available Options ({len(q.options)}):**")
                    st.write(q.options)
                elif q.field_type in {"short_answer", "paragraph", "date", "time"}:
                    st.caption("Free-form / structured input field (no predefined choice options).")

                if q.validation:
                    st.markdown("**Validation & Constraints:**")
                    st.json(q.validation, expanded=False)

                if q.locator_metadata:
                    st.markdown("**DOM Locator Metadata (for Prompt 3/4):**")
                    st.json(q.locator_metadata, expanded=False)

        with st.expander("Raw JSON Schema (Export Preview)", expanded=False):
            st.json(schema.to_dict(), expanded=False)


def _render_data_mapping_page(
    settings: Settings,
    db: DatabaseManager,
) -> None:
    """Render Page 4: Complete 8-step Data Mapping & Record Validation workflow."""
    render_data_mapping_page(settings=settings, db=db, navigate_cb=_navigate_to)


def _render_execution_history_page(db: DatabaseManager) -> None:
    """Render Page 5: Filterable automation registry and record execution logs."""
    render_page_header(
        title="Execution History",
        subtitle="Audit saved automation jobs, inspect configurations, and review submission telemetry.",
    )

    filter_col, _ = st.columns([1, 3])
    with filter_col:
        status_filter = st.selectbox(
            "Filter by Status",
            options=["all", "draft", "ready", "running", "completed", "failed", "paused"],
            key="history_status_filter",
        )

    automations = db.list_automations(limit=100, status=status_filter)
    if not automations:
        st.info("No automations match the selected filter.")
        return

    df_history = pd.DataFrame(
        [
            {
                "ID": a["id"],
                "Name": a["name"],
                "Form URL": a["form_url"],
                "Source Type": a["source_type"],
                "Records": a["total_records"],
                "Success": a["success_count"],
                "Failed": a["failed_count"],
                "Status": a["status"].upper(),
                "Created (UTC)": a["created_at"],
            }
            for a in automations
        ]
    )
    st.dataframe(df_history, use_container_width=True, hide_index=True)

    st.markdown("---")
    st.subheader("Automation Inspector")
    selected_id = st.selectbox(
        "Inspect Automation Details",
        options=[a["id"] for a in automations],
        format_func=lambda aid: next(
            (f"#{a['id']} · {a['name']}" for a in automations if a["id"] == aid),
            str(aid),
        ),
        key="history_detail_select",
    )
    detail = db.get_automation(selected_id)
    if detail:
        d1, d2 = st.columns([2, 1])
        with d1:
            st.markdown(f"**Form URL:** `{detail['form_url']}`")
            st.markdown(f"**Source Reference:** `{detail['source_reference']}`")
            st.markdown(f"**Detected Columns ({len(detail['columns'])}):** {', '.join(f'`{c}`' for c in detail['columns']) or 'None'}")
        with d2:
            st.json(detail["config"], expanded=False)
            if st.button("Delete Automation", type="secondary", key=f"del_auto_{detail['id']}"):
                db.delete_automation(detail["id"])
                if st.session_state.get("active_automation_id") == detail["id"]:
                    st.session_state.pop("active_automation_id", None)
                st.success(f"Deleted automation #{detail['id']}.")
                st.rerun()

        sessions = db.list_execution_sessions(automation_id=detail["id"], limit=20)
        if sessions:
            st.markdown("##### Execution Sessions")
            sess_df = pd.DataFrame(
                [
                    {
                        "Session #": s["id"],
                        "Mode": s["mode"].upper(),
                        "Status": s["status"].upper(),
                        "Eligible": s["total_eligible"],
                        "Succeeded": s["success_count"],
                        "Failed": s["failed_count"],
                        "Uncertain": s["uncertain_count"],
                        "Skipped": s["skipped_count"],
                        "Started (UTC)": s["started_at"],
                        "Completed (UTC)": s.get("completed_at") or "—",
                    }
                    for s in sessions
                ]
            )
            st.dataframe(sess_df, use_container_width=True, hide_index=True)

        submissions = db.get_record_submissions(automation_id=detail["id"])
        if submissions:
            st.markdown("##### Protected Record Submissions & Export Report")
            sub_df = pd.DataFrame(
                [
                    {
                        "Row #": r["source_row"],
                        "Status": r["status"],
                        "Retries": r["retry_count"],
                        "Error Category": r.get("error_category") or "—",
                        "Confirmation / Error": r.get("confirmation_evidence") or r.get("error_message") or "—",
                        "User Resolved": bool(r.get("resolved_by_user", 0)),
                        "Completed (UTC)": r["completed_at"],
                    }
                    for r in submissions
                ]
            )
            st.dataframe(sub_df, use_container_width=True, hide_index=True)

            exp_c1, exp_c2 = st.columns(2)
            with exp_c1:
                st.download_button(
                    "Export Execution Report (CSV)",
                    data=sub_df.to_csv(index=False).encode("utf-8"),
                    file_name=f"automation_{detail['id']}_report.csv",
                    mime="text/csv",
                    use_container_width=True,
                )
            with exp_c2:
                st.download_button(
                    "Export Execution Report (JSON)",
                    data=json.dumps(
                        {"automation": detail, "sessions": sessions, "submissions": submissions},
                        indent=2,
                    ).encode("utf-8"),
                    file_name=f"automation_{detail['id']}_report.json",
                    mime="application/json",
                    use_container_width=True,
                )

        logs = db.get_execution_logs(automation_id=detail["id"], limit=50)
        st.markdown("##### Record Execution Logs")
        if logs:
            st.dataframe(pd.DataFrame(logs), use_container_width=True, hide_index=True)
        else:
            st.caption("No record-level submissions executed yet for this automation.")


def _render_settings_page(
    settings: Settings,
    db: DatabaseManager,
    sheets_service: GoogleSheetsService,
    browser_mgr: BrowserManager,
) -> None:
    """Render Page 6: Persistent application, Playwright, Google Sheets, and log settings."""
    render_page_header(
        title="Settings",
        subtitle="Configure Playwright runtime defaults, Google Sheets credentials, and application logging.",
    )

    tab_general, tab_sheets, tab_logs = st.tabs(
        ["Browser & Execution", "Google Sheets API", "Logs & Storage"]
    )

    with tab_general:
        with st.form("settings_general_form"):
            c1, c2 = st.columns(2)
            with c1:
                browser_engine = st.selectbox(
                    "Playwright Browser Engine",
                    options=list(SUPPORTED_BROWSER_ENGINES),
                    index=SUPPORTED_BROWSER_ENGINES.index(settings.playwright_browser)
                    if settings.playwright_browser in SUPPORTED_BROWSER_ENGINES
                    else 0,
                )
                browser_channel = st.selectbox(
                    "Browser Channel",
                    options=list(SUPPORTED_BROWSER_CHANNELS),
                    index=SUPPORTED_BROWSER_CHANNELS.index(settings.playwright_channel)
                    if settings.playwright_channel in SUPPORTED_BROWSER_CHANNELS
                    else 0,
                    help="'auto' uses Playwright Chromium or falls back to authorized Microsoft Edge if Chromium is blocked.",
                )
                browser_executable_path = st.text_input(
                    "Custom Browser Executable Path (optional)",
                    value=settings.playwright_executable_path,
                    placeholder=r"e.g. C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                )
                headless = st.checkbox("Run Browser in Headless Mode", value=settings.playwright_headless)
                stop_on_error = st.checkbox(
                    "Stop Batch on First Submission Error",
                    value=settings.stop_on_error,
                )
                log_level = st.selectbox(
                    "Application Log Level",
                    options=list(SUPPORTED_LOG_LEVELS),
                    index=SUPPORTED_LOG_LEVELS.index(settings.log_level)
                    if settings.log_level in SUPPORTED_LOG_LEVELS
                    else 1,
                )

            with c2:
                browser_timeout_ms = st.number_input(
                    "Browser Timeout (ms)",
                    min_value=5000,
                    max_value=120000,
                    value=int(settings.browser_timeout_ms),
                    step=1000,
                )
                submission_delay_sec = st.number_input(
                    "Default Delay Between Submissions (sec)",
                    min_value=0.0,
                    max_value=60.0,
                    value=float(settings.submission_delay_sec),
                    step=0.5,
                )
                max_retries = st.number_input(
                    "Max Retries Per Failed Record",
                    min_value=0,
                    max_value=5,
                    value=int(settings.max_retries),
                    step=1,
                )
                max_upload_size_mb = st.number_input(
                    "Max Spreadsheet Upload Size (MB)",
                    min_value=1,
                    max_value=200,
                    value=int(settings.max_upload_size_mb),
                    step=1,
                )

            submitted = st.form_submit_button("Save Persistent Settings", type="primary")
            if submitted:
                db.set_many_settings(
                    {
                        "browser_engine": browser_engine,
                        "browser_channel": browser_channel,
                        "browser_executable_path": browser_executable_path.strip(),
                        "headless": headless,
                        "stop_on_error": stop_on_error,
                        "log_level": log_level,
                        "browser_timeout_ms": int(browser_timeout_ms),
                        "submission_delay_sec": float(submission_delay_sec),
                        "max_retries": int(max_retries),
                        "max_upload_size_mb": int(max_upload_size_mb),
                    }
                )
                st.session_state.pop("browser_diag_cache", None)
                get_logger("settings").info("Updated persistent settings via Settings UI.")
                st.success("Settings saved to SQLite and applied.")
                st.rerun()

        with st.expander("Environment Browser Diagnostics", expanded=False):
            env_browsers = browser_mgr.detect_environment_browsers()
            st.json(env_browsers)

    with tab_sheets:
        status_info = sheets_service.get_integration_status()
        st.markdown(f"**Current Mode:** {status_info['status_label']}")
        st.markdown(f"**Credentials Path:** `{status_info['credentials_path']}`")
        with st.expander("Google Sheets Service Account Setup Instructions", expanded=False):
            st.markdown(sheets_service.get_setup_instructions())

        cred_upload = st.file_uploader(
            "Upload Google Service Account JSON (optional)",
            type=["json"],
            key="settings_gsheet_creds_upload",
        )
        if cred_upload is not None:
            try:
                parsed_json = json.loads(cred_upload.getvalue().decode("utf-8"))
                if parsed_json.get("type") != "service_account" or "client_email" not in parsed_json:
                    st.error("Uploaded JSON does not appear to be a valid Google Service Account key.")
                else:
                    target_path = settings.google_credentials_path
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    target_path.write_bytes(cred_upload.getvalue())
                    db.set_setting("google_credentials_path", str(target_path))
                    st.success(
                        f"Saved Service Account credentials for `{parsed_json['client_email']}`."
                    )
            except Exception as exc:
                st.error(f"Invalid JSON file: {exc}")

    with tab_logs:
        db_health = db.check_health()
        st.markdown(f"**SQLite Database:** `{db_health['path']}` ({db_health['size_kb']} KB)")
        st.markdown(f"**Upload Directory:** `{settings.upload_dir}`")
        st.markdown(f"**Log File:** `{settings.log_file}`")

        recent_lines = read_recent_logs(settings.log_file, limit=80)
        st.text_area(
            "Recent Application Logs",
            value="\n".join(recent_lines) if recent_lines else "No log entries recorded yet.",
            height=260,
            disabled=True,
        )


def main() -> None:
    """Application entrypoint."""
    _inject_saas_styles()
    settings, db, _browser_mgr, browser_diag, sheets_service = _load_runtime_context()

    # Handle programmatic navigation safely before sidebar radio renders
    if "pending_nav" in st.session_state:
        target = st.session_state.pop("pending_nav")
        if target in NAV_PAGES:
            st.session_state["current_page"] = target
            st.session_state["sidebar_nav_radio"] = target

    if "current_page" not in st.session_state:
        st.session_state["current_page"] = NAV_PAGES[0]

    db_health = db.check_health()
    active_auto = None
    if "active_automation_id" in st.session_state:
        active_auto = db.get_automation(st.session_state["active_automation_id"])

    selected_page = render_sidebar(
        current_page=st.session_state["current_page"],
        db_healthy=bool(db_health.get("healthy", False)),
        browser_status_label=browser_diag.status.value,
        active_automation=active_auto,
    )
    st.session_state["current_page"] = selected_page

    if selected_page == "Dashboard":
        stats = db.get_dashboard_stats()
        recent = db.list_automations(limit=8)
        sheets_status = sheets_service.get_integration_status()
        next_page = render_dashboard(
            stats=stats,
            recent_automations=recent,
            db_health=db_health,
            browser_diag=browser_diag,
            sheets_status=sheets_status,
        )
        if next_page:
            _navigate_to(next_page)

    elif selected_page == "New Automation":
        _render_new_automation_page(settings=settings, db=db)

    elif selected_page == "Form Analysis":
        _render_form_analysis_page(
            db=db,
            browser_mgr=_browser_mgr,
            browser_diag=browser_diag,
        )

    elif selected_page == "Data Mapping":
        _render_data_mapping_page(settings=settings, db=db)

    elif selected_page == "Run Automation":
        render_execution_page(settings=settings, db=db, navigate_cb=_navigate_to)

    elif selected_page == "Execution History":
        _render_execution_history_page(db=db)

    elif selected_page == "Settings":
        _render_settings_page(
            settings=settings,
            db=db,
            sheets_service=sheets_service,
            browser_mgr=_browser_mgr,
        )


if __name__ == "__main__":
    main()
