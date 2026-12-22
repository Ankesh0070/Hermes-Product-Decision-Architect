"""The loop has no way to touch the outside world on its own, and imports nothing it should not."""
import ast
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "hermes_agent"
FILES = sorted(SRC.glob("*.py"))
ALLOWED_THIRD = {"secbase", "hermes_agent"}
FORBIDDEN_STDLIB = {"os", "subprocess", "socket", "ssl", "http", "urllib", "ftplib", "smtplib", "shutil", "pathlib", "tempfile", "ctypes",
                    "multiprocessing", "asyncio", "requests", "sqlite3", "pickle", "marshal", "importlib", "runpy"}
FORBIDDEN_CALLS = {"eval", "exec", "compile", "__import__", "open", "input", "print"}


def imports(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                yield a.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            yield (node.module or "").split(".")[0]


def test_the_package_has_the_files_it_should():
    assert {f.name for f in FILES} >= {"__init__.py", "loop.py", "types.py", "testing.py", "plan.py", "planner.py", "approval.py"}


def test_only_the_standard_library_and_secbase_are_imported():
    for f in FILES:
        for name in imports(ast.parse(f.read_text(encoding="utf-8"))):
            assert name in sys.stdlib_module_names or name in ALLOWED_THIRD, (f.name, name)


def test_the_loop_itself_can_not_reach_files_processes_or_the_network():
    for f in FILES:
        if f.name == "testing.py":
            continue
        for name in imports(ast.parse(f.read_text(encoding="utf-8"))):
            assert name not in FORBIDDEN_STDLIB, (f.name, name)


def test_no_dynamic_code_and_no_printing():
    for f in FILES:
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in FORBIDDEN_CALLS, (f.name, node.func.id, node.lineno)


def test_no_project_or_provider_names_in_the_core():
    for f in FILES:
        text = f.read_text(encoding="utf-8").lower()
        for word in ("anthropic", "openai", "circlesup", "almabetter", "ankesh"):
            assert word not in text, (f.name, word)
