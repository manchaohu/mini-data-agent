"""Unified navigation for the four professional applications. Launch: ``mda ui pro --workspace WS``."""

from __future__ import annotations

import streamlit as st

st.set_page_config(page_title="Mini Data Agent: professional apps", layout="wide")
navigation = st.navigation(
    [
        st.Page("quality_page.py", title="Data Quality Agent", url_path="quality"),
        st.Page("diagnosis_page.py", title="Data Diagnosis Agent", url_path="diagnosis"),
        st.Page("sql_page.py", title="SQL Advisor", url_path="sql"),
        st.Page("semantic_page.py", title="Semantic Assistant", url_path="semantic"),
    ]
)
navigation.run()
