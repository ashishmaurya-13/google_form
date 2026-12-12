"""SaaS sidebar navigation and quick environment status widget."""

from __future__ import annotations

import html
from typing import Any

import streamlit as st

from components.status_panel import render_status_badge
from config.constants import APP_NAME, APP_VERSION, NAV_ICONS, NAV_PAGES


def render_sidebar(
    current_page: str,
    db_healthy: bool,
    browser_status_label: str,
    active_automation: dict[str, Any] | None = None,
) -> str:
    """Render sidebar branding, 6-page navigation, and live status summary."""
    with st.sidebar:
        st.markdown(
            f"""
            <div style="padding:4px 0 14px 0;">
                <div style="display:flex;align-items:center;gap:10px;margin-bottom:6px;">
                    <div style="width:34px;height:34px;border-radius:10px;
                                background:linear-gradient(135deg,#3b82f6,#6366f1);
                                display:flex;align-items:center;justify-content:center;
                                color:#fff;font-weight:700;font-size:1rem;">
                        SF
                    </div>
                    <div>
                        <div style="font-weight:700;font-size:0.98rem;line-height:1.2;">
                            {html.escape(APP_NAME)}
                        </div>
                        <div style="font-size:0.72rem;opacity:0.65;">
                            v{html.escape(APP_VERSION)} · Automation Suite
                        </div>
                    </div>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        st.caption("WORKSPACE NAVIGATION")
        selected = st.radio(
            label="Navigation",
            options=list(NAV_PAGES),
            index=list(NAV_PAGES).index(current_page) if current_page in NAV_PAGES else 0,
            format_func=lambda page: f"{NAV_ICONS.get(page, '•')}  {page}",
            label_visibility="collapsed",
            key="sidebar_nav_radio",
        )

        st.markdown("<div style='height:12px;'></div>", unsafe_allow_html=True)
        st.caption("SYSTEM STATUS")

        db_badge = render_status_badge("Connected" if db_healthy else "Error", "healthy" if db_healthy else "error")
        browser_variant = (
            "healthy"
            if browser_status_label.lower() in {"ready", "active"}
            else "error"
            if browser_status_label.lower() in {"error", "unavailable"}
            else "disconnected"
        )
        browser_badge = render_status_badge(browser_status_label, browser_variant)

        st.markdown(
            f"""
            <div class="saas-sidebar-box">
                <div class="saas-card-row" style="margin-bottom:8px;">
                    <span style="font-size:0.8rem;opacity:0.8;">Database</span>
                    {db_badge}
                </div>
                <div class="saas-card-row">
                    <span style="font-size:0.8rem;opacity:0.8;">Browser</span>
                    {browser_badge}
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        if active_automation:
            st.markdown("<div style='height:10px;'></div>", unsafe_allow_html=True)
            st.caption("ACTIVE DRAFT / JOB")
            st.markdown(
                f"""
                <div class="saas-sidebar-box">
                    <div style="font-size:0.84rem;font-weight:600;margin-bottom:3px;">
                        #{active_automation['id']} · {html.escape(str(active_automation['name']))}
                    </div>
                    <div style="font-size:0.75rem;opacity:0.72;">
                        {active_automation.get('total_records', 0)} record(s) · {html.escape(str(active_automation.get('status', 'draft')).upper())}
                    </div>
                </div>
                """,
                unsafe_allow_html=True,
            )

    return selected
