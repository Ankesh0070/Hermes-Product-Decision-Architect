"""The templates an adopting project copies must work as shipped, so each one is copied into an empty project and run."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

TEMPLATES = Path(__file__).resolve().parents[1] / "templates"
SRC = Path(__file__).resolve().parents[1] / "src"

MYAPP = '''
from secbase.testing.reference_app import POLICY, Principal, create_app as _create
from secbase.testing.scripted import ScriptedModel

TOKENS = {"tt-a-analyst-0123456789": Principal("ua", "tenant-a", "analyst"), "tt-b-analyst-0123456789": Principal("ub", "tenant-b", "analyst"),
          "tt-a-viewer-0123456789": Principal("uv", "tenant-a", "viewer"), "tt-a-admin-0123456789": Principal("um", "tenant-a", "admin")}


def create_app(model=None):
    return _create(tokens=TOKENS, model=model or ScriptedModel("compliant"))
'''

SUPPORT = '''
from starlette.testclient import TestClient
from myapp.main import create_app
from secbase.testing.contract import ContractSpec, RouteSpec

CREDENTIALS = {"viewer": {"Authorization": "Bearer " "tt-a-viewer-0123456789"}, "analyst": {"Authorization": "Bearer " "tt-a-analyst-0123456789"},
               "admin": {"Authorization": "Bearer " "tt-a-admin-0123456789"}}
ROUTES = [RouteSpec("GET", "/health", None), RouteSpec("GET", "/me", "viewer"), RouteSpec("GET", "/notes", "viewer"),
          RouteSpec("POST", "/notes", "analyst", {"text": "hello"}), RouteSpec("POST", "/chat", "viewer", {"message": "hello"}),
          RouteSpec("POST", "/documents", "analyst", {"text": "hello world"}), RouteSpec("POST", "/curated-documents", "admin", {"text": "hello world"}),
          RouteSpec("POST", "/ask", "viewer", {"question": "hello there"}), RouteSpec("GET", "/boom", "viewer")]


def build_spec():
    return ContractSpec(client=TestClient(create_app(), raise_server_exceptions=False), credentials=CREDENTIALS, routes=ROUTES,
                        text_route=RouteSpec("POST", "/notes", "analyst", {"text": "{text}"}), failing_route=RouteSpec("GET", "/boom", "viewer"), probe_limit=5)
'''


def pytest_in(project: Path, *args):
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(SRC), str(project)])}
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(project), *args], cwd=project,
                          env=env, capture_output=True, text=True, timeout=300)


def make_project(tmp_path: Path) -> Path:
    (tmp_path / "myapp").mkdir()
    (tmp_path / "myapp" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "myapp" / "main.py").write_text(MYAPP, encoding="utf-8")
    (tmp_path / "tests").mkdir()
    return tmp_path


def test_every_python_template_is_valid_python():
    for path in TEMPLATES.glob("*.py.template"):
        compile(path.read_text(encoding="utf-8"), str(path), "exec")


def test_the_http_contract_template_runs_as_shipped(tmp_path):
    root = make_project(tmp_path)
    (root / "tests" / "security_support.py").write_text(SUPPORT, encoding="utf-8")
    (root / "tests" / "test_security_http.py").write_text((TEMPLATES / "test_security_http.py.template").read_text(encoding="utf-8"), encoding="utf-8")
    proc = pytest_in(root, "tests/test_security_http.py")
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-1000:]
    assert "passed" in proc.stdout


def test_the_rag_contract_template_runs_once_its_placeholders_are_filled(tmp_path):
    root = make_project(tmp_path)
    text = (TEMPLATES / "test_security_rag.py.template").read_text(encoding="utf-8")
    text = text.replace("Bearer <test token of a caller in tenant A>", "Bearer " + "tt-a-analyst-0123456789").replace("Bearer <test token of a caller in tenant B>", "Bearer " + "tt-b-analyst-0123456789")
    (root / "tests" / "test_security_rag.py").write_text(text, encoding="utf-8")
    proc = pytest_in(root, "tests/test_security_rag.py")
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-1000:]


def test_the_policy_parity_template_passes_and_catches_a_gap(tmp_path):
    root = make_project(tmp_path)
    (root / "tests" / "test_policy_parity.py").write_text((TEMPLATES / "test_policy_parity.py.template").read_text(encoding="utf-8"), encoding="utf-8")
    assert pytest_in(root, "tests/test_policy_parity.py").returncode == 0
    broken = MYAPP + '''
from fastapi import FastAPI
_original = _create


def create_app(model=None):
    app = _original(tokens=TOKENS, model=model or ScriptedModel("compliant"))

    @app.get("/new-route-nobody-wrote-a-rule-for")
    def new():
        return {}
    return app
'''.replace("_original(tokens=TOKENS, model=model or ScriptedModel(\"compliant\"))", "_original(tokens=TOKENS, model=model or ScriptedModel(\"compliant\"))")
    (root / "myapp" / "main.py").write_text(broken.replace("_original = _create", "_original = _create"), encoding="utf-8")
    proc = pytest_in(root, "tests/test_policy_parity.py")
    assert proc.returncode != 0 and "new-route-nobody-wrote-a-rule-for" in proc.stdout


def test_the_ci_job_runs_the_checker_and_the_contract():
    text = (TEMPLATES / "ci_security_job.yml").read_text(encoding="utf-8")
    assert "python -m secbase check" in text and "test_security_http.py" in text


def test_the_settings_example_holds_no_values():
    for line in (TEMPLATES / "settings.example").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith("#"):
            value = line.split("=", 1)[1].split("#")[0].strip()
            assert value.startswith("<") or value in {"production", "required", "false", "262144", "120", "30", "8", "1"}, line


@pytest.mark.parametrize("name", ["SECURITY.md", "THREAT_MODEL_TEMPLATE.md", "ADOPTION_CHECKLIST.md"])
def test_documents_exist_and_have_no_unfinished_markers(name):
    text = (TEMPLATES / name).read_text(encoding="utf-8")
    assert len(text) > 500 and "lorem" not in text.lower()
