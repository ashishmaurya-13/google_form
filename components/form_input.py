"""Google Form URL input and live validation component."""

from __future__ import annotations

import streamlit as st

from services.validation import ValidationResult, validate_google_form_url

SAMPLE_GOOGLE_FORM_URL = (
    "https://docs.google.com/forms/d/e/1FAIpQLSfDemoFoundationFormExample12345/viewform"
)


def render_form_input(
    initial_url: str = "",
    key_prefix: str = "new_auto",
) -> tuple[str, ValidationResult]:
    """Render Input 1 (Google Form URL) with live validation feedback."""
    st.markdown("#### 1. Target Google Form")
    st.caption(
        "Paste the public responder URL (`/viewform` or `forms.gle/...`) of the Google Form to automate."
    )

    state_key = f"{key_prefix}_form_url"
    if state_key not in st.session_state:
        st.session_state[state_key] = initial_url

    col_input, col_btn = st.columns([4, 1])
    with col_btn:
        st.markdown("<div style='height:28px;'></div>", unsafe_allow_html=True)
        if st.button("Use Sample URL", key=f"{key_prefix}_sample_form", use_container_width=True):
            st.session_state[state_key] = SAMPLE_GOOGLE_FORM_URL
            st.rerun()

    with col_input:
        form_url = st.text_input(
            "Google Form URL",
            key=state_key,
            placeholder="https://docs.google.com/forms/d/e/.../viewform",
        )

    validation = validate_google_form_url(form_url)

    if form_url.strip():
        if validation.is_valid:
            form_id = validation.details.get("form_id", "N/A")
            st.success(f"{validation.message} Extracted Form ID: `{form_id}`")
            if validation.normalized_value and validation.normalized_value != form_url.strip():
                st.caption(f"Normalized URL: `{validation.normalized_value}`")
            for warning in validation.warnings:
                st.warning(warning)
        else:
            st.error(validation.message)
    else:
        st.info("Waiting for Google Form URL input.")

    return form_url.strip(), validation
