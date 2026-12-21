"""What the browser side can show or ship: no prompts, no secrets, no stack traces, no source maps, no raw API text.

Hermes has no JavaScript of its own: the console is Streamlit (Python, rendered on the server), so the "frontend bundle"
is the framework's, not ours. What can leak is therefore (1) what our Python hands to the page, (2) the framework's own
error pages, and (3) files that would be served or published. All three are checked here.
"""
import ast
import re
import subprocess
from pathlib import Path

import pytest

from app import agent

ROOT = Path(__file__).resolve().parent.parent
UI_FILES = sorted((ROOT / "ui").rglob("*.py"))
CONFIG = ROOT / ".streamlit" / "config.toml"


def tracked() -> list:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True).stdout.decode("utf-8", "replace")
    return [f for f in out.split("\0") if f]


def settings() -> dict:
    """The few keys we set, read without a TOML library (3.10 has none): {section.key: value}."""
    out, section = {}, ""
    for line in CONFIG.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("["):
            section = line.strip("[]")
        elif "=" in line:
            key, value = (s.strip() for s in line.split("=", 1))
            out[f"{section}.{key}"] = value.strip('"')
    return out


# ============================================================================================ the framework's own surface
def test_the_console_is_configured_to_show_no_errors_menus_or_usage_tracking():
    s = settings()
    assert s["client.showErrorDetails"] == "none"          # an exception shows a fixed message, not a traceback
    assert s["client.toolbarMode"] == "viewer"             # no developer menu
    assert s["global.developmentMode"] == "false"
    assert s["server.headless"] == "true" and s["server.enableXsrfProtection"] == "true"
    assert s["server.fileWatcherType"] == "none" and s["server.runOnSave"] == "false"
    assert s["browser.gatherUsageStats"] == "false"
    assert s["logger.level"] != "debug"


def test_the_console_configuration_holds_no_secret_and_is_the_committed_one():
    text = CONFIG.read_text(encoding="utf-8")
    assert not re.search(r"(?i)(secret|password|token|api_?key|cookieSecret)\s*=", text)
    ignored = subprocess.run(["git", "check-ignore", "-q", ".streamlit/config.toml"], cwd=ROOT).returncode == 0
    assert not ignored                                                        # .gitignore must not hide it from a commit


def test_the_console_never_prints_an_exception_or_a_traceback_to_the_page():
    risky = re.compile(r"st\.exception|import traceback|format_exc|print_exc|st\.write\(\s*(e|exc|error|problem)\s*\)|str\((e|exc)\)")
    found = [(p.name, m.group(0)) for p in UI_FILES for m in [risky.search(p.read_text(encoding="utf-8"))] if m]
    assert found == []


# ============================================================================================ nothing secret ships
def test_no_source_map_minified_bundle_or_script_is_tracked():
    bad = [f for f in tracked() if re.search(r"\.(map|min\.js|min\.css|bundle\.js|chunk\.js|js|jsx|ts|tsx|mjs|cjs|wasm)$", f, re.I)]
    assert bad == []
    for f in tracked():
        if f.endswith((".html", ".htm", ".svg")):
            assert "sourceMappingURL" not in (ROOT / f).read_text(encoding="utf-8", errors="replace")


def test_the_hygiene_check_refuses_a_source_map_and_a_pointer_to_one(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("hygiene", ROOT / "scripts" / "check_repo_hygiene.py")
    hygiene = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hygiene)
    for name in ("app.js.map", "x.css.map", "bare.map", "site.min.js", "site.min.css", "vendor.bundle.js", "main.chunk.js"):
        assert hygiene.forbidden_path(f"ui/static/{name}"), name
    assert hygiene.forbidden_path("ui/hermes_console/format.py") is None
    assert hygiene.SOURCE_MAP_REFERENCE.search("//# " + "sourceMappingURL=app.js.map")
    assert hygiene.SOURCE_MAP_REFERENCE.search("/*# " + "sourceMappingURL=a.css.map */")
    assert not hygiene.SOURCE_MAP_REFERENCE.search("the sourceMappingURL comment is discussed in docs")


def test_the_console_code_carries_no_prompt_no_key_and_no_server_side_module():
    prompt_lines = [ln.strip() for ln in agent.SYSTEM_PROMPT.splitlines() if len(ln.strip()) > 40]
    assert prompt_lines
    for path in UI_FILES:
        text = path.read_text(encoding="utf-8")
        assert not any(line in text for line in prompt_lines), path.name
        assert not re.search(r"hpk_[A-Za-z0-9_\-]{20,}|sk-ant-|ANTHROPIC_API_KEY", text), path.name
        tree = ast.parse(text)
        for node in ast.walk(tree):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module or ""] if isinstance(node, ast.ImportFrom) and node.level == 0 else []
            assert not [n for n in names if n == "app" or n.startswith("app.")], (path.name, names)


def test_the_documents_do_not_reproduce_the_shipped_system_prompt():
    prompt_lines = [ln.strip() for ln in agent.SYSTEM_PROMPT.splitlines() if len(ln.strip()) > 60]
    for doc in [*(ROOT / "docs").glob("*.md"), ROOT / "README.md"]:
        text = doc.read_text(encoding="utf-8")
        assert [line for line in prompt_lines if line in text] == [], doc.name


def test_the_deployment_files_serve_no_source_and_run_no_debug_server():
    for path in (ROOT / "deploy").rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
            assert not re.search(r"--reload|--debug|developmentMode\s*=\s*true|DEBUG\s*=\s*(1|true)", text, re.I), path.name


# ============================================================================================ what our code hands to the page
TEXT_CALLS = {"markdown", "caption", "warning", "error", "info", "success", "write", "subheader", "header", "title", "text"}
RAW_SOURCES = re.compile(r"\.message\b|\.actor\b|\.get\(\s*['\"](status|message|detail|error|name|actor)['\"]"
                         r"|getattr\([^)]*['\"](message|actor|status|detail)['\"]")
WRAPPED = re.compile(r"^(md|code|badge|escape)\(")


def test_text_that_came_from_the_api_is_escaped_before_it_is_put_on_a_page():
    """An f-string handed to st.markdown & co. may not interpolate an error message, a person's name or a status straight
    from an API answer: those go through md()/code() (format.py). Hostile text must show as typed, never as a link or image."""
    problems = []
    for path in UI_FILES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for call in ast.walk(tree):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr in TEXT_CALLS):
                continue
            for arg in call.args:
                for fv in ast.walk(arg):
                    if isinstance(fv, ast.FormattedValue):
                        source = ast.unparse(fv.value)
                        if RAW_SOURCES.search(source) and not WRAPPED.match(source) and "md(" not in source and "code(" not in source:
                            problems.append((path.name, call.lineno, source))
    assert problems == []
