"""Maintenance page - enable/disable portal maintenance mode (Admin only)."""
import streamlit as st

import database as db
from shared import (
    inject_global_styles,
    render_logo,
    require_login,
    sidebar_nav,
    clear_read_caches,
)

st.set_page_config(
    page_title="Maintenance - CTA Portal",
    page_icon=":material/build:",
    layout="centered",
)
inject_global_styles()

user = require_login()
if user["role"] != "Admin":
    st.error("Access denied.")
    st.stop()

sidebar_nav(user)
render_logo()
st.title("Competency Technical Assessment (CTA) Portal")
st.subheader("Maintenance Mode")

maintenance_enabled = db.maintenance_mode()
st.warning(
    "When enabled, Candidates and Reviewers cannot sign in or use the portal. "
    "Administrators remain able to access this page and turn maintenance mode off."
)
with st.form("maintenance_mode"):
    enable_maintenance = st.checkbox(
        "Make the portal unavailable to Candidates and Reviewers",
        value=maintenance_enabled,
    )
    if st.form_submit_button("Save Maintenance Mode", type="primary"):
        db.set_maintenance_mode(user["id"], enable_maintenance)
        clear_read_caches()
        st.success(
            "Maintenance mode enabled." if enable_maintenance else "Maintenance mode disabled."
        )
        st.rerun()

st.divider()
st.subheader("Database Backup")
st.write(
    "Create a complete backup of the private portal database schema and its data. "
    "The backup is saved on the server running this app, not downloaded to the browser."
)
st.caption(
    f"Backup folder: `{db.backup_directory()}`. Supabase Storage files are not included."
)
with st.form("database_backup"):
    acknowledge_backup = st.checkbox(
        "I understand this creates a confidential database backup on this server.",
    )
    if st.form_submit_button("Create Database Backup", type="primary", disabled=not acknowledge_backup):
        try:
            with st.spinner("Creating database backup..."):
                backup_path = db.backup_database(user["id"])
            st.success(f"Database backup created: {backup_path.name}")
            st.caption(f"Saved to: {backup_path.parent}")
        except db.DatabaseError as exc:
            st.error(str(exc))
