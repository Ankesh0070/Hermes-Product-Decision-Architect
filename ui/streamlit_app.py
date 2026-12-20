"""Hermes operator console: entry point. Run with `streamlit run ui/streamlit_app.py`.

This file only signs the operator in and builds the navigation; every page lives in hermes_console/views/ and is
started by a two-line file in console_pages/. See hermes_console/__init__.py for the layout and docs/CONSOLE.md for use.
"""
import os
import sys

import streamlit as st
from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))     # so `hermes_console` imports however Streamlit is launched
load_dotenv()

from hermes_console import auth, pages  # noqa: E402  (after the path and .env are set up)

st.set_page_config(page_title="Hermes operator console", page_icon="🧭", layout="wide")


def build_navigation(identity) -> "st.navigation":
    """Every page is listed; one the role cannot use is marked 🔒 and explains why when opened."""
    sections: dict = {}
    for spec in pages.PAGE_SPECS:
        icon = spec.icon if identity.can(spec.permission) else "🔒"
        sections.setdefault(spec.section, []).append(
            st.Page(spec.file, title=spec.title, icon=icon, url_path=spec.url_path, default=spec.default))
    return st.navigation(sections)


identity = auth.gate()
auth.render_identity_sidebar(identity)
build_navigation(identity).run()
