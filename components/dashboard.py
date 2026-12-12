"""Main SaaS Dashboard view backed by SQLite statistics and live diagnostics."""

from __future__ import annotations

from typing import Any

import pandas as pd
import streamlit as st

from components.status_panel import (
    render_page_header,
    render_planned_feature_banner,
    render_status_badge,
    render_system_status_panel,
)
from config.constants import DEVELOPMENT_ROADMAP
from core.browser_manager import BrowserDiagnostics


def render_dashboard(
    stats: dict[str, Any],
    recent_automations: list[dict[str, Any]],
    db_health: dict[str, Any],
    browser_diag: BrowserDiagnostics,
    sheets_status: dict[str, Any],
) -> str | None:
    """Render the Dashboard page. Returns an optional navigation target if clicked."""
    next_page: str | None = None

    render_page_header(
        title="Automation Command Center",
        subtitle="Monitor batch form submissions, data pipelines, and browser readiness.",
    )

    # Top KPI Row
    k1, k2, k3, k4 = st.columns(4)
    with k1:
        st.metric(
            label="Total Automations",
            value=stats.get("total_automations", 0),
            delta=f"{stats.get('draft_automations', 0)} configured",
        )
    with k2:
        st.metric(
            label="Total Records Processed",
            value=stats.get("total_records_processed", 0),
            delta=f"{stats.get('total_records_queued', 0)} queued",
        )
    with k3:
        st.metric(
            label="Successful Submissions",
            value=stats.get("successful_submissions", 0),
            delta=f"{stats.get('success_rate', 0.0)}% rate",
        )
    with k4:
        st.metric(
            label="Failed Submissions",
            value=stats.get("failed_submissions", 0),
            delta="0 active errors" if stats.get("failed_submissions", 0) == 0 else "Review logs",
            delta_color="inverse",
        )

    st.markdown("<div style='height:8px;'></div>", unsafe_allow_html=True)

    # Quick Action + System Status
    st.subheader("System & Browser Connectivity")
    test_clicked = render_system_status_panel(
        db_health=db_health,
        browser_diag=browser_diag,
        sheets_status=sheets_status,
        on_test_browser=True,
    )
    if test_clicked:
        st.session_state["trigger_browser_verify"] = True
        st.rerun()

    st.markdown("<div style='height:12px;'></div>", unsafe_allow_html=True)

    # Recent Activity + Quick Start
    col_activity, col_roadmap = st.columns([3, 2], gap="large")

    with col_activity:
        header_col, btn_col = st.columns([3, 1])
        with header_col:
            st.subheader("Recent Automation Activity")
        with btn_col:
            if st.button("+ New Automation", type="primary", use_container_width=True):
                next_page = "New Automation"

        if recent_automations:
            table_rows = [
                {
                    "ID": item["id"],
                    "Automation Name": item["name"],
                    "Source": item["source_type"].replace("_", " ").title(),
                    "Records": item["total_records"],
                    "Success": item["success_count"],
                    "Failed": item["failed_count"],
                    "Status": item["status"].upper(),
                    "Updated (UTC)": item["updated_at"],
                }
                for item in recent_automations
            ]
            st.dataframe(pd.DataFrame(table_rows), use_container_width=True, hide_index=True)

            if st.button("View Full Execution History", use_container_width=False):
                next_page = "Execution History"
        else:
            st.info(
                "No automations configured yet. Click **+ New Automation** to connect a Google Form "
                "and upload your first Excel, CSV, or Google Sheet."
            )

    with col_roadmap:
        st.subheader("Platform Build Roadmap")
        for step in DEVELOPMENT_ROADMAP:
            status_val = step["status"]
            variant = (
                "completed"
                if status_val == "Completed"
                else "active"
                if status_val == "Active"
                else "planned"
            )
            badge = render_status_badge(status_val, variant)
            st.markdown(
                f"""
                <div class="saas-card" style="padding:12px 14px;margin-bottom:10px;">
                    <div class="saas-card-row" style="margin-bottom:4px;">
                        <span style="font-weight:600;font-size:0.88rem;">{step['phase']}: {step['title']}</span>
                        {badge}
                    </div>
                    <div style="font-size:0.8rem;opacity:0.76;">{step['description']}</div>
                </div>
                """,
                unsafe_allow_html=True,
            )

    render_planned_feature_banner(
        phase_label="Suite Complete",
        feature_title="End-to-End Automation Pipeline Ready",
        description=(
            "All 5 development phases are integrated: Foundation, Form Intelligence, "
            "Intelligent Field Mapping, Browser Execution Engine, and Persistent History & Reporting."
        ),
        capabilities=[
            "Analyze live Google Forms via Playwright (with authorized Microsoft Edge / Chromium support)",
            "Validate & normalize Excel, CSV, and Google Sheets datasets into ExecutionPayloads",
            "Run Preview (dry-run) or Confirmed Real Submissions with SQLite duplicate protection",
        ],
    )

    return next_page
