"""Streamlit Run Automation execution interface with pause/resume/stop and duplicate protection."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Callable

import pandas as pd
import streamlit as st

from components.status_panel import (
    render_page_header,
    render_status_badge,
)
from config.constants import ExecutionSessionStatus, SubmissionOutcome
from config.settings import Settings
from core.browser_manager import BrowserManager
from core.database import DatabaseManager
from core.execution_engine import ExecutionEngine
from core.form_filler import FormFiller

# Process-local guard preventing multiple simultaneous execution threads per automation
_WORKER_LOCK = threading.Lock()
_ACTIVE_THREADS: dict[int, threading.Thread] = {}


def _is_worker_alive(automation_id: int) -> bool:
    with _WORKER_LOCK:
        th = _ACTIVE_THREADS.get(automation_id)
        if th is not None and th.is_alive():
            return True
        if th is not None and not th.is_alive():
            _ACTIVE_THREADS.pop(automation_id, None)
        return False


def _launch_execution_worker(
    db_path: Path,
    automation_id: int,
    mode: str,
    user_confirmed: bool,
    delay_sec: float,
    max_retries: int,
    headless: bool,
    browser_engine: str,
    timeout_ms: int,
    browser_channel: str = "auto",
    executable_path: str = "",
    resume_session_id: int | None = None,
) -> bool:
    """Spawn a single background thread for `ExecutionEngine.run_batch`."""
    with _WORKER_LOCK:
        existing = _ACTIVE_THREADS.get(automation_id)
        if existing is not None and existing.is_alive():
            return False

        def _worker() -> None:
            worker_db = DatabaseManager(db_path)
            worker_browser = BrowserManager(
                browser_engine=browser_engine,
                headless=headless,
                timeout_ms=timeout_ms,
                browser_channel=browser_channel,
                executable_path=executable_path,
            )
            worker_filler = FormFiller(worker_browser)
            engine = ExecutionEngine(
                db=worker_db,
                browser_manager=worker_browser,
                form_filler=worker_filler,
            )
            try:
                engine.run_batch(
                    automation_id=automation_id,
                    mode=mode,
                    user_confirmed=user_confirmed,
                    delay_sec=delay_sec,
                    max_retries=max_retries,
                    headless=headless,
                    resume_session_id=resume_session_id,
                )
            finally:
                with _WORKER_LOCK:
                    _ACTIVE_THREADS.pop(automation_id, None)

        th = threading.Thread(
            target=_worker,
            name=f"autofiller-exec-{automation_id}",
            daemon=True,
        )
        _ACTIVE_THREADS[automation_id] = th
        th.start()
        return True


def render_execution_page(
    settings: Settings,
    db: DatabaseManager,
    navigate_cb: Callable[[str], None],
) -> None:
    """Render the Run Automation page with preview/real modes, controls, and live progress."""
    render_page_header(
        title="Run Automation",
        subtitle="Execute validated form submissions sequentially with duplicate protection, retries, and pause/resume controls.",
    )

    automations = db.list_automations(limit=50)
    if not automations:
        st.info("No saved automations found. Create an automation and validate mappings first.")
        if st.button("Go to New Automation", type="primary"):
            navigate_cb("New Automation")
        return

    active_id = st.session_state.get("active_automation_id")
    ids = [a["id"] for a in automations]
    default_idx = ids.index(active_id) if active_id in ids else 0

    selected_id = st.selectbox(
        "Select Automation to Execute",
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
        key="exec_page_select_auto",
    )
    st.session_state["active_automation_id"] = selected_id
    auto = db.get_automation(selected_id)
    if not auto:
        return

    schema_row = db.get_form_schema(selected_id) or db.get_form_schema_by_url(auto["form_url"])
    mapping_bundle = db.get_mapping_bundle(selected_id)
    validation_payload = (mapping_bundle or {}).get("validation_payload") or {}

    if not schema_row or not validation_payload.get("records"):
        st.warning(
            "This automation does not have a saved Form Schema and validated Execution Payload yet. "
            "Complete **Form Analysis** and **Data Mapping -> Save Mapping** first."
        )
        c1, c2 = st.columns(2)
        with c1:
            if st.button("Go to Form Analysis", use_container_width=True):
                navigate_cb("Form Analysis")
        with c2:
            if st.button("Go to Data Mapping", type="primary", use_container_width=True):
                navigate_cb("Data Mapping")
        return

    summary = validation_payload.get("summary") or {}
    spreadsheet_meta = validation_payload.get("spreadsheet") or {}
    prior_submissions = db.get_record_submissions(selected_id)
    prior_success = sum(1 for r in prior_submissions if r["status"] == SubmissionOutcome.SUCCESS.value)
    prior_uncertain = [r for r in prior_submissions if r["status"] == SubmissionOutcome.UNCERTAIN.value and not r.get("resolved_by_user")]
    prior_failed = sum(1 for r in prior_submissions if r["status"] == SubmissionOutcome.FAILED.value)

    # Top Context Summary Card
    form_title = schema_row.get("form_title") or auto.get("form_title") or auto["form_url"]
    src_name = (
        Path(auto["source_reference"]).name
        if auto["source_type"] != "google_sheets"
        else auto["source_reference"]
    )
    st.markdown(
        f"""
        <div class="saas-card">
            <div class="saas-card-row">
                <div>
                    <div style="font-size:1.05rem;font-weight:700;">{form_title}</div>
                    <div class="saas-card-meta">Form URL: <code>{auto['form_url']}</code></div>
                    <div class="saas-card-meta">Spreadsheet: <code>{src_name}</code> · Worksheet: <code>{auto.get('sheet_name') or 'Default'}</code></div>
                </div>
                <div>{render_status_badge(auto['status'], auto['status'])}</div>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    # Record Readiness & Historical Counters
    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Total Records", spreadsheet_meta.get("total_records", auto["total_records"]))
    m2.metric("Ready Records", summary.get("ready_records", spreadsheet_meta.get("ready_records", 0)))
    m3.metric("Needs Review", summary.get("needs_review_records", spreadsheet_meta.get("needs_review_records", 0)))
    m4.metric("Invalid Records", summary.get("invalid_records", spreadsheet_meta.get("invalid_records", 0)))
    m5.metric("Previously Completed", prior_success)

    st.markdown("---")
    st.markdown("#### Execution Mode & Runtime Configuration")

    cfg_c1, cfg_c2, cfg_c3, cfg_c4 = st.columns(4)
    with cfg_c1:
        exec_mode_label = st.radio(
            "Execution Mode",
            options=["Preview / Test Mode (No Submit)", "Real Submission Mode"],
            index=0,
            key=f"exec_mode_{selected_id}",
            help="Preview mode opens the form, fills/verifies fields, and stops before clicking Submit.",
        )
        mode = "preview" if exec_mode_label.startswith("Preview") else "real"
    with cfg_c2:
        delay_sec = st.number_input(
            "Delay Between Submissions (sec)",
            min_value=0.0,
            max_value=60.0,
            value=float(auto.get("config", {}).get("submission_delay_sec", settings.submission_delay_sec)),
            step=0.5,
            key=f"exec_delay_{selected_id}",
        )
    with cfg_c3:
        max_retries = st.number_input(
            "Max Retries (Confirmed Failures)",
            min_value=0,
            max_value=5,
            value=int(auto.get("config", {}).get("max_retries", settings.max_retries)),
            step=1,
            key=f"exec_retries_{selected_id}",
        )
    with cfg_c4:
        headless = st.checkbox(
            "Headless Browser",
            value=bool(auto.get("config", {}).get("headless", settings.playwright_headless)),
            key=f"exec_headless_{selected_id}",
        )

    # Explicit Pre-Execution Confirmation Gate
    user_confirmed = True
    if mode == "real":
        st.warning(
            "**Real Submission Warning:** Running in Real Submission Mode will submit live responses to "
            "the target Google Form for all eligible `READY` records (skipping rows already marked `SUCCESS` "
            "or unresolved `UNCERTAIN` in SQLite). Local duplicate protection cannot guarantee prevention "
            "of duplicates if a submission reaches Google after a confirmation timeout."
        )
        user_confirmed = st.checkbox(
            "I confirm that I want to submit real Google Form responses for eligible READY records.",
            value=False,
            key=f"exec_confirm_{selected_id}",
        )
    else:
        st.info(
            "**Preview / Test Mode Active:** Fields will be populated and verified in the browser, "
            "but the Submit button will **never** be clicked."
        )

    # Session State & Execution Controls
    latest_session = db.get_latest_execution_session(selected_id)
    active_db_session = db.get_active_execution_session(selected_id)
    worker_running = _is_worker_alive(selected_id)

    # Guard against stale DB 'running' state after an unexpected process restart
    if active_db_session is not None and not worker_running:
        st.warning(
            f"Detected an interrupted execution session (#{active_db_session['id']}) from a previous run. "
            "You can safely mark it paused/stopped or resume from persisted record states."
        )
        if st.button("Recover Interrupted Session as Paused", key=f"recover_sess_{selected_id}"):
            db.update_execution_session(active_db_session["id"], status=ExecutionSessionStatus.PAUSED.value)
            st.rerun()

    can_resume = (
        latest_session is not None
        and latest_session["status"] == ExecutionSessionStatus.PAUSED.value
        and not worker_running
    )
    ready_count = int(summary.get("ready_records", spreadsheet_meta.get("ready_records", 0)))

    st.markdown("#### Execution Controls")
    b1, b2, b3, b4 = st.columns(4)
    with b1:
        start_disabled = worker_running or active_db_session is not None or ready_count == 0 or (mode == "real" and not user_confirmed)
        start_clicked = st.button(
            "Start Execution" if mode == "real" else "Start Preview Run",
            type="primary",
            disabled=start_disabled,
            use_container_width=True,
            key=f"btn_exec_start_{selected_id}",
        )
    with b2:
        pause_disabled = not worker_running or active_db_session is None
        pause_clicked = st.button(
            "Pause Execution",
            disabled=pause_disabled,
            use_container_width=True,
            key=f"btn_exec_pause_{selected_id}",
        )
    with b3:
        resume_disabled = not can_resume or (mode == "real" and not user_confirmed)
        resume_clicked = st.button(
            "Resume Execution",
            disabled=resume_disabled,
            use_container_width=True,
            key=f"btn_exec_resume_{selected_id}",
        )
    with b4:
        stop_disabled = not worker_running or active_db_session is None
        stop_clicked = st.button(
            "Stop Execution",
            disabled=stop_disabled,
            use_container_width=True,
            key=f"btn_exec_stop_{selected_id}",
        )

    if start_clicked:
        launched = _launch_execution_worker(
            db_path=db.db_path,
            automation_id=selected_id,
            mode=mode,
            user_confirmed=user_confirmed,
            delay_sec=float(delay_sec),
            max_retries=int(max_retries),
            headless=headless,
            browser_engine=settings.playwright_browser,
            timeout_ms=settings.browser_timeout_ms,
            browser_channel=settings.playwright_channel,
            executable_path=settings.playwright_executable_path,
        )
        if launched:
            st.toast("Execution worker started.")
            time.sleep(0.2)
            st.rerun()
        else:
            st.warning("An execution worker is already active for this automation.")

    if pause_clicked and active_db_session is not None:
        db.request_session_pause(active_db_session["id"])
        st.info("Pause requested — execution will pause safely after the current record completes.")

    if stop_clicked and active_db_session is not None:
        db.request_session_stop(active_db_session["id"])
        st.warning("Stop requested — execution will halt safely after the current record completes.")

    if resume_clicked and latest_session is not None:
        launched = _launch_execution_worker(
            db_path=db.db_path,
            automation_id=selected_id,
            mode=latest_session.get("mode", mode),
            user_confirmed=user_confirmed,
            delay_sec=float(delay_sec),
            max_retries=int(max_retries),
            headless=headless,
            browser_engine=settings.playwright_browser,
            timeout_ms=settings.browser_timeout_ms,
            browser_channel=settings.playwright_channel,
            executable_path=settings.playwright_executable_path,
            resume_session_id=int(latest_session["id"]),
        )
        if launched:
            st.toast("Resuming paused execution session.")
            time.sleep(0.2)
            st.rerun()

    # Live Progress & Summary View
    latest_session = db.get_latest_execution_session(selected_id)
    if latest_session is not None:
        _render_session_progress(latest_session, worker_running)

    # Uncertain Record Resolution Queue (Section 7)
    if prior_uncertain:
        st.markdown("---")
        st.markdown("#### Resolve UNCERTAIN Submissions")
        st.caption(
            "These records timed out after clicking Submit and are locked from automatic retries. "
            "Verify whether they appear in your Google Form responses before resolving."
        )
        for urec in prior_uncertain:
            with st.expander(f"Row {urec['source_row']} — UNCERTAIN ({urec.get('error_message', '')})", expanded=True):
                rc1, rc2, rc3 = st.columns([2, 1, 1])
                note = rc1.text_input("Verification Note", key=f"un_note_{urec['id']}", placeholder="Checked Google Form responses...")
                if rc2.button("Confirm Submitted (SUCCESS)", key=f"un_ok_{urec['id']}", use_container_width=True):
                    db.resolve_uncertain_record(urec["id"], SubmissionOutcome.SUCCESS.value, note or "Confirmed by user")
                    st.rerun()
                if rc3.button("Mark Failed (Allow Retry)", key=f"un_fail_{urec['id']}", use_container_width=True):
                    db.resolve_uncertain_record(urec["id"], SubmissionOutcome.FAILED.value, note or "Verified absent; safe to retry")
                    st.rerun()

    # Execution Activity Log & Per-Record Statuses
    st.markdown("---")
    st.markdown("#### Execution Activity Log & Record Outcomes")
    logs = db.get_execution_logs(automation_id=selected_id, limit=50)
    if logs:
        log_df = pd.DataFrame(
            [
                {
                    "Time (UTC)": l["executed_at"],
                    "Source Row": l.get("source_row", 0),
                    "Record #": l["record_index"],
                    "Status": l["status"],
                    "Retries": l.get("retry_count", 0),
                    "Category": l.get("error_category", "") or "—",
                    "Message / Evidence": l.get("confirmation_evidence") or l.get("error_message") or "—",
                    "Duration (ms)": l.get("duration_ms", 0),
                }
                for l in logs
            ]
        )
        st.dataframe(log_df, use_container_width=True, hide_index=True)

        shots = [l["screenshot_path"] for l in logs if l.get("screenshot_path") and Path(l["screenshot_path"]).exists()]
        if shots:
            with st.expander(f"Diagnostic Screenshots ({len(shots)})", expanded=False):
                for sp in shots[:5]:
                    st.caption(sp)
                    st.image(sp, use_container_width=True)
    else:
        st.caption("No execution activity recorded for this automation yet.")

    if prior_failed > 0 and not worker_running:
        st.info(
            f"{prior_failed} record(s) have `FAILED` status. Clicking Start Execution in Real Mode "
            "will skip already-`SUCCESS` records via duplicate protection and re-attempt eligible `READY` rows."
        )

    # Auto-refresh cleanly while worker is active
    if worker_running:
        time.sleep(1.0)
        st.rerun()


def _render_session_progress(session: dict[str, Any], worker_running: bool) -> None:
    total_el = max(1, int(session.get("total_eligible", 0)))
    attempted = int(session.get("attempted_count", 0))
    skipped = int(session.get("skipped_count", 0))
    progress_val = min(1.0, (attempted + skipped) / total_el) if session.get("total_eligible", 0) > 0 else 0.0

    status_str = str(session.get("status", "pending"))
    badge = render_status_badge(status_str, status_str)

    st.markdown(
        f"""
        <div class="saas-card">
            <div class="saas-card-row">
                <div>
                    <span class="saas-card-label">Session #{session['id']} ({session.get('mode', 'real').upper()} MODE)</span>
                    <div class="saas-card-meta">
                        Current Record Index: {session.get('current_record_index', 0)} ·
                        Current Source Row: {session.get('current_source_row', 0)} ·
                        Started: {session.get('started_at', '')}
                    </div>
                </div>
                <div>{badge}</div>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    st.progress(progress_val, text=f"Processed {attempted} eligible record(s) (Status: {status_str.upper()})")

    s1, s2, s3, s4, s5 = st.columns(5)
    s1.metric("Attempted", attempted)
    s2.metric("Succeeded", session.get("success_count", 0))
    s3.metric("Failed", session.get("failed_count", 0))
    s4.metric("Uncertain", session.get("uncertain_count", 0))
    s5.metric("Skipped / Protected", skipped)

    if session.get("error_summary"):
        st.error(f"Session halted: {session['error_summary']}")
