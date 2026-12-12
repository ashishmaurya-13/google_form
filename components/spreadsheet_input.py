"""Spreadsheet input component supporting Excel/CSV uploads and Google Sheets URLs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import streamlit as st

from core.spreadsheet_reader import SpreadsheetData, SpreadsheetReader
from services.google_sheets import GoogleSheetsService
from services.validation import validate_google_sheet_url, validate_uploaded_file


def render_spreadsheet_input(
    reader: SpreadsheetReader,
    key_prefix: str = "new_auto",
) -> SpreadsheetData | None:
    """Render Input 2 (Excel/CSV upload or Google Sheets URL) with live preview."""
    st.markdown("#### 2. Data Source (Excel / CSV / Google Sheets)")
    st.caption(
        "Upload a `.xlsx`, `.xls`, or `.csv` file, or connect a Google Sheets URL containing your records."
    )

    tab_upload, tab_gsheet = st.tabs(["Upload Excel / CSV", "Google Sheets URL"])

    loaded_data: SpreadsheetData | None = st.session_state.get(f"{key_prefix}_loaded_sheet")

    with tab_upload:
        uploaded = st.file_uploader(
            "Choose a spreadsheet file",
            type=["xlsx", "xls", "csv"],
            key=f"{key_prefix}_file_uploader",
            help=f"Maximum file size: {reader.max_upload_size_mb} MB",
        )

        if uploaded is not None:
            file_bytes = uploaded.getvalue()
            file_check = validate_uploaded_file(
                filename=uploaded.name,
                size_bytes=len(file_bytes),
                max_size_mb=reader.max_upload_size_mb,
            )

            if not file_check.is_valid:
                st.error(file_check.message)
            else:
                file_sig = f"{uploaded.name}:{len(file_bytes)}"
                saved_sig_key = f"{key_prefix}_saved_file_sig"
                saved_path_key = f"{key_prefix}_saved_file_path"

                if st.session_state.get(saved_sig_key) != file_sig:
                    saved_path = reader.save_uploaded_bytes(uploaded.name, file_bytes)
                    st.session_state[saved_sig_key] = file_sig
                    st.session_state[saved_path_key] = str(saved_path)

                local_path = Path(st.session_state[saved_path_key])
                try:
                    sheet_names = reader.get_excel_sheet_names(local_path)
                    selected_sheet: str | None = sheet_names[0] if sheet_names else None
                    if len(sheet_names) > 1:
                        selected_sheet = st.selectbox(
                            "Select Worksheet",
                            options=sheet_names,
                            key=f"{key_prefix}_worksheet_select",
                        )

                    loaded_data = reader.read_file(local_path, sheet_name=selected_sheet)
                    st.session_state[f"{key_prefix}_loaded_sheet"] = loaded_data
                    st.success(
                        f"File `{uploaded.name}` loaded ({loaded_data.row_count} rows, "
                        f"{len(loaded_data.columns)} columns)."
                    )
                except Exception as exc:
                    st.error(f"Could not parse spreadsheet: {exc}")
                    loaded_data = None

    with tab_gsheet:
        sheets_service = GoogleSheetsService()
        status_info = sheets_service.get_integration_status()
        st.caption(f"Integration mode: **{status_info['status_label']}**")

        gsheet_url = st.text_input(
            "Google Sheets URL",
            key=f"{key_prefix}_gsheet_url",
            placeholder="https://docs.google.com/spreadsheets/d/<spreadsheet_id>/edit#gid=0",
        )

        if gsheet_url.strip():
            url_check = validate_google_sheet_url(gsheet_url)
            if url_check.is_valid:
                st.success(
                    f"{url_check.message} Spreadsheet ID: `{url_check.details.get('spreadsheet_id')}`"
                )
                if st.button("Fetch & Preview Google Sheet", key=f"{key_prefix}_fetch_gsheet"):
                    with st.spinner("Fetching Google Sheet data..."):
                        fetched, msg = reader.read_google_sheet(gsheet_url)
                    if fetched is not None:
                        loaded_data = fetched
                        st.session_state[f"{key_prefix}_loaded_sheet"] = fetched
                        st.success(msg)
                    else:
                        st.error(msg)
            else:
                st.error(url_check.message)

    # Render live preview if data is loaded
    if loaded_data is not None:
        _render_data_preview(loaded_data)

    return loaded_data


def _render_data_preview(data: SpreadsheetData) -> None:
    """Display validation metrics and top rows of the loaded spreadsheet."""
    st.markdown("---")
    st.markdown("##### Dataset Preview & Schema Summary")

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Valid Records", data.row_count)
    m2.metric("Columns", len(data.columns))
    completeness = (
        f"{data.validation.details.get('completeness_pct', 100.0)}%"
        if data.validation
        else "N/A"
    )
    m3.metric("Completeness", completeness)
    m4.metric("Duplicates", data.duplicate_row_count)
    m5.metric("Active Sheet", data.active_sheet or "Default")

    if data.validation and data.validation.warnings:
        for warn in data.validation.warnings:
            st.warning(warn)

    preview_rows: int = min(10, max(1, data.row_count))
    preview_df = data.dataframe.head(preview_rows).copy()
    if len(data.row_numbers) >= len(preview_df):
        preview_df.insert(0, "Row #", data.row_numbers[: len(preview_df)])
    st.dataframe(preview_df, use_container_width=True, hide_index=True)

    with st.expander("Detected Columns, Types & Sample Values", expanded=False):
        samples: dict[str, Any] = data.sample_values()
        col_rows = [
            {
                "Column Name": col,
                "Inferred Type": data.column_types.get(col, "text"),
                "Sample Value": samples.get(col, ""),
                "Empty Cells": sum(1 for v in data.dataframe[col].tolist() if not str(v).strip()),
            }
            for col in data.columns
        ]
        st.dataframe(col_rows, use_container_width=True, hide_index=True)
