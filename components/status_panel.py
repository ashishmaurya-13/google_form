"""Status indicators, badges, system health panel, and roadmap notices."""

from __future__ import annotations

import html
from typing import Any

import streamlit as st

from config.constants import APP_PHASE, APP_VERSION, BrowserStatus
from core.browser_manager import BrowserDiagnostics

_BADGE_STYLES: dict[str, tuple[str, str, str]] = {
    "success": ("rgba(16, 185, 129, 0.14)", "#10b981", "rgba(16, 185, 129, 0.35)"),
    "completed": ("rgba(16, 185, 129, 0.14)", "#10b981", "rgba(16, 185, 129, 0.35)"),
    "ready": ("rgba(16, 185, 129, 0.14)", "#10b981", "rgba(16, 185, 129, 0.35)"),
    "healthy": ("rgba(16, 185, 129, 0.14)", "#10b981", "rgba(16, 185, 129, 0.35)"),
    "active": ("rgba(59, 130, 246, 0.14)", "#3b82f6", "rgba(59, 130, 246, 0.35)"),
    "running": ("rgba(59, 130, 246, 0.14)", "#3b82f6", "rgba(59, 130, 246, 0.35)"),
    "analyzing": ("rgba(59, 130, 246, 0.14)", "#3b82f6", "rgba(59, 130, 246, 0.35)"),
    "draft": ("rgba(148, 163, 184, 0.16)", "#94a3b8", "rgba(148, 163, 184, 0.35)"),
    "stopped": ("rgba(148, 163, 184, 0.16)", "#94a3b8", "rgba(148, 163, 184, 0.35)"),
    "disconnected": ("rgba(148, 163, 184, 0.16)", "#94a3b8", "rgba(148, 163, 184, 0.35)"),
    "planned": ("rgba(139, 92, 246, 0.14)", "#8b5cf6", "rgba(139, 92, 246, 0.35)"),
    "warning": ("rgba(245, 158, 11, 0.14)", "#f59e0b", "rgba(245, 158, 11, 0.35)"),
    "paused": ("rgba(245, 158, 11, 0.14)", "#f59e0b", "rgba(245, 158, 11, 0.35)"),
    "uncertain": ("rgba(245, 158, 11, 0.14)", "#f59e0b", "rgba(245, 158, 11, 0.35)"),
    "failed": ("rgba(239, 68, 68, 0.14)", "#ef4444", "rgba(239, 68, 68, 0.35)"),
    "error": ("rgba(239, 68, 68, 0.14)", "#ef4444", "rgba(239, 68, 68, 0.35)"),
    "unavailable": ("rgba(239, 68, 68, 0.14)", "#ef4444", "rgba(239, 68, 68, 0.35)"),
}


def render_status_badge(label: str, variant: str | None = None) -> str:
    """Return an HTML pill badge string compatible with dark and light themes."""
    key = (variant or label).strip().lower()
    bg, fg, border = _BADGE_STYLES.get(
        key,
        ("rgba(148, 163, 184, 0.16)", "#94a3b8", "rgba(148, 163, 184, 0.35)"),
    )
    safe_label = html.escape(label.upper())
    return (
        f'<span style="display:inline-flex;align-items:center;gap:6px;'
        f"padding:3px 10px;border-radius:999px;font-size:0.72rem;font-weight:600;"
        f"letter-spacing:0.04em;background:{bg};color:{fg};border:1px solid {border};\">"
        f'<span style="width:6px;height:6px;border-radius:50%;background:{fg};"></span>'
        f"{safe_label}</span>"
    )


def render_page_header(title: str, subtitle: str, badge_label: str = APP_PHASE) -> None:
    """Render a consistent SaaS page header with a phase/status pill."""
    badge_html = render_status_badge(badge_label, "active")
    st.markdown(
        f"""
        <div class="saas-header">
            <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:16px;flex-wrap:wrap;">
                <div>
                    <div style="font-size:1.55rem;font-weight:700;letter-spacing:-0.02em;margin-bottom:4px;">
                        {html.escape(title)}
                    </div>
                    <div style="font-size:0.92rem;opacity:0.78;">
                        {html.escape(subtitle)}
                    </div>
                </div>
                <div style="display:flex;align-items:center;gap:8px;padding-top:4px;">
                    {badge_html}
                    <span style="font-size:0.75rem;opacity:0.65;font-weight:500;">v{html.escape(APP_VERSION)}</span>
                </div>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def render_planned_feature_banner(
    phase_label: str,
    feature_title: str,
    description: str,
    capabilities: list[str],
) -> None:
    """Display a clear, informative notice for Prompt 2-5 capabilities."""
    badge = render_status_badge(phase_label, "planned")
    items_html = "".join(
        f'<li style="margin:4px 0;font-size:0.88rem;opacity:0.86;">{html.escape(item)}</li>'
        for item in capabilities
    )
    st.markdown(
        f"""
        <div class="saas-card" style="border-left:4px solid #8b5cf6;">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:8px;flex-wrap:wrap;">
                <div style="font-size:1.02rem;font-weight:600;">{html.escape(feature_title)}</div>
                {badge}
            </div>
            <p style="font-size:0.9rem;opacity:0.82;margin:0 0 10px 0;">
                {html.escape(description)}
            </p>
            <ul style="margin:0;padding-left:18px;">
                {items_html}
            </ul>
        </div>
        """,
        unsafe_allow_html=True,
    )


def render_system_status_panel(
    db_health: dict[str, Any],
    browser_diag: BrowserDiagnostics,
    sheets_status: dict[str, Any],
    on_test_browser: bool = False,
) -> bool:
    """Render live application, database, browser, and Sheets API status cards.

    Returns True if the user clicked the browser connection test button.
    """
    db_ok = bool(db_health.get("healthy", False))
    db_badge = render_status_badge("Online" if db_ok else "Error", "healthy" if db_ok else "error")

    app_badge = render_status_badge("Operational", "healthy")

    browser_variant = (
        "healthy"
        if browser_diag.status in {BrowserStatus.READY, BrowserStatus.ACTIVE}
        else "error"
        if browser_diag.status in {BrowserStatus.ERROR, BrowserStatus.UNAVAILABLE}
        else "disconnected"
    )
    browser_badge = render_status_badge(browser_diag.status.value, browser_variant)

    sheets_ok = bool(sheets_status.get("overall_ready", False))
    sheets_badge = render_status_badge(
        "Private + Public" if sheets_status.get("ready_for_private_sheets") else "Public Mode",
        "healthy" if sheets_ok else "warning",
    )

    col1, col2 = st.columns(2)
    with col1:
        st.markdown(
            f"""
            <div class="saas-card">
                <div class="saas-card-row">
                    <span class="saas-card-label">Application Core</span>
                    {app_badge}
                </div>
                <div class="saas-card-meta">Foundation Runtime · v{html.escape(APP_VERSION)}</div>
                <hr class="saas-divider" />
                <div class="saas-card-row">
                    <span class="saas-card-label">SQLite Persistence</span>
                    {db_badge}
                </div>
                <div class="saas-card-meta">
                    {html.escape(str(db_health.get("message", "")))} ({db_health.get("size_kb", 0.0)} KB)
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

    with col2:
        st.markdown(
            f"""
            <div class="saas-card">
                <div class="saas-card-row">
                    <span class="saas-card-label">Playwright Browser ({html.escape(browser_diag.browser_engine)})</span>
                    {browser_badge}
                </div>
                <div class="saas-card-meta">{html.escape(browser_diag.message)}</div>
                <hr class="saas-divider" />
                <div class="saas-card-row">
                    <span class="saas-card-label">Google Sheets Integration</span>
                    {sheets_badge}
                </div>
                <div class="saas-card-meta">{html.escape(str(sheets_status.get("status_label", "")))}</div>
            </div>
            """,
            unsafe_allow_html=True,
        )

    clicked = False
    if on_test_browser:
        clicked = st.button(
            "Test Playwright Browser Connection",
            use_container_width=False,
            key="btn_test_browser_conn",
        )
    return clicked
