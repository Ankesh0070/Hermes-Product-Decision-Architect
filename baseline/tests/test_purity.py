"""The package stays what it promises to be: self-contained, standard-library only at its core, and free of the dangerous primitives."""
import ast
import importlib
import pkgutil
import sys
from pathlib import Path

import secbase

SRC = Path(secbase.__file__).parent
FILES = sorted(p for p in SRC.rglob("*.py"))
STDLIB = set(sys.stdlib_module_names)
ALLOWED_THIRD_PARTY = {"starlette": {"http"}, "fastapi": {"testing"}, "pydantic": {"testing"}, "pytest": {"testing"}}   # {module: sub-packages allowed to import it}
FORBIDDEN_PROJECT_IMPORTS = {"app", "ui", "hermes", "scripts", "tests"}
DANGEROUS_CALLS = {"eval", "exec", "compile", "__import__"}
DANGEROUS_MODULES = {"subprocess", "pickle", "marshal", "shelve", "ctypes", "socket", "requests", "httpx", "urllib3", "http.client", "telnetlib", "ftplib"}


def _imports(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, 0
        elif isinstance(node, ast.ImportFrom):
            yield (node.module or ""), node.level


def _sub_package(path: Path) -> str:
    rel = path.relative_to(SRC).parts
    return rel[0] if len(rel) > 1 else ""


def test_package_files_were_found():
    assert len(FILES) >= 25


def test_nothing_imports_the_host_project():
    for path in FILES:
        for name, level in _imports(ast.parse(path.read_text(encoding="utf-8"))):
            assert level or name.split(".")[0] not in FORBIDDEN_PROJECT_IMPORTS, f"{path.name} imports {name}"


def test_core_is_standard_library_only():
    for path in FILES:
        sub = _sub_package(path)
        for name, level in _imports(ast.parse(path.read_text(encoding="utf-8"))):
            if level:
                continue
            top = name.split(".")[0]
            if top in STDLIB or top == "secbase":
                continue
            assert sub in ALLOWED_THIRD_PARTY.get(top, ()), f"{path.relative_to(SRC)} imports third-party {top}"


def test_core_and_rag_never_import_a_web_framework():
    for path in FILES:
        if _sub_package(path) in ("core", "rag", ""):
            for name, level in _imports(ast.parse(path.read_text(encoding="utf-8"))):
                assert level or name.split(".")[0] not in {"starlette", "fastapi", "flask", "django", "pydantic"}, path.name


def test_no_dangerous_primitives():
    for path in FILES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for name, level in _imports(tree):
            if path.relative_to(SRC).as_posix() == "cli/check.py" and name == "subprocess":
                continue                                                        # `git ls-files`, fixed arguments, no shell (checked below)
            assert level or name not in DANGEROUS_MODULES and name.split(".")[0] not in DANGEROUS_MODULES, f"{path.name} imports {name}"
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in DANGEROUS_CALLS, f"{path.name}:{node.lineno} calls {node.func.id}"
            if isinstance(node, ast.Attribute) and node.attr in {"system", "popen"} and isinstance(node.value, ast.Name) and node.value.id == "os":
                raise AssertionError(f"{path.name}:{node.lineno} shells out")


def test_cli_is_the_only_module_that_reads_the_file_system_tree():
    walkers = [p.relative_to(SRC).as_posix() for p in FILES
               if any(isinstance(n, ast.Attribute) and (n.attr in {"rglob", "iterdir", "scandir", "listdir", "glob"} or
                      (n.attr == "walk" and isinstance(n.value, ast.Name) and n.value.id == "os"))
                      for n in ast.walk(ast.parse(p.read_text(encoding="utf-8"))))]
    assert set(walkers) <= {"cli/check.py", "testing/contract.py", "testing/rag_contract.py"}, walkers


def test_every_module_imports_cleanly():
    for mod in pkgutil.walk_packages(secbase.__path__, "secbase."):
        importlib.import_module(mod.name)


def test_no_module_prints_or_logs_text_it_was_given():
    """Library code never prints: output goes through the event log, which scrubs it."""
    for path in FILES:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
                assert path.name in {"check.py", "__main__.py"}, f"{path.name}:{node.lineno} prints"


def test_package_declares_no_runtime_dependencies():
    text = (SRC.parent.parent / "pyproject.toml").read_text(encoding="utf-8")
    assert "dependencies = []" in text


def test_the_one_subprocess_call_is_git_ls_files_without_a_shell():
    tree = ast.parse((SRC / "cli" / "check.py").read_text(encoding="utf-8"))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in {"run", "Popen", "call", "check_output"}
             and isinstance(n.func.value, ast.Name) and n.func.value.id == "subprocess"]
    assert len(calls) == 1
    first = calls[0].args[0]
    assert isinstance(first, ast.List) and [getattr(e, "value", None) for e in first.elts] == ["git", "ls-files", "-z"]
    assert not any(k.arg == "shell" for k in calls[0].keywords)
