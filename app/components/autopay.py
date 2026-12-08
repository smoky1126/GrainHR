"""Shared Hang Seng autopay CSV download widget."""

import streamlit as st


def offer_autopay(payments, reference, file_name, key, label, width="content"):
    """One Hang Seng upload. People without a usable account are named and left out."""
    from payroll.documents.autopay_csv import autopay_csv

    text, skipped = autopay_csv(payments, reference)
    if skipped:
        listed = "、".join(f"{item['name']}（{item['reason']}）" for item in skipped[:8])
        st.caption(f"未寫進過數檔：{listed}")
    if not text:
        return
    st.download_button(
        label, text.encode("utf-8"), file_name=file_name, mime="text/csv",
        icon=":material/account_balance:", key=key, on_click="ignore", width=width,
    )
