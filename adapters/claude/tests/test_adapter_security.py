"""The adapter reaches nothing on its own and carries nothing the loop had removed."""
import ast
import socket
import subprocess
import sys
from pathlib import Path

from hermes_agent import Stop

from adapter_helpers import INJECTION, SECRET, App
from fake_client import FakeClient, reply, text, thinking, tool_use

SRC = Path(__file__).resolve().parents[1] / "src" / "hermes_claude_adapter"
ALLOWED = {"json", "time", "dataclasses", "typing", "secbase", "hermes_agent"}
FORBIDDEN_CALLS = {"eval", "exec", "compile", "__import__", "open", "input", "print"}


def test_a_secret_a_tool_returned_is_not_sent_to_the_model_or_kept():
    app = App([reply(tool_use("leak", {})), reply(text("done"))])
    result = app.run()
    assert result.stop == Stop.DONE and app.client.rejections == []
    for where in (app.sent(), repr(result), app.dump(), repr(app.infos)):
        assert SECRET not in where


def test_an_instruction_in_a_tool_result_reaches_the_request_only_as_the_loops_marker():
    app = App([reply(tool_use("fetch_page", {})), reply(text("done"))])
    assert app.run().stop == Stop.DONE
    assert INJECTION not in app.sent()
    assert app.calls == []


def test_a_whole_run_opens_no_socket(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a socket was opened")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    client = FakeClient([reply(thinking(), tool_use("add", {"a": 1, "b": 2})), reply(text("3"))])
    assert App(client).run().stop == Stop.DONE and client.rejections == []


def _trees():
    files = sorted(SRC.glob("*.py"))
    assert {f.name for f in files} == {"__init__.py", "adapter.py", "convert.py", "errors.py"}
    return [(f.name, ast.parse(f.read_text(encoding="utf-8"))) for f in files]


def test_it_imports_no_sdk_and_nothing_that_reaches_files_the_environment_or_the_network():
    for name, tree in _trees():
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                modules = [node.module]
            else:
                continue
            for module in modules:
                assert module.split(".")[0] in ALLOWED, (name, module)


def test_no_dynamic_code_no_files_and_no_printing():
    for name, tree in _trees():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in FORBIDDEN_CALLS, (name, node.func.id, node.lineno)


def test_importing_it_does_not_load_a_provider_sdk():
    code = ("import sys\nsys.path[:0] = %r\nimport hermes_claude_adapter\n"
            "sys.exit(1 if any(m.split('.')[0] == 'anthropic' for m in sys.modules) else 0)\n") % (sys.path,)
    assert subprocess.run([sys.executable, "-c", code], timeout=60).returncode == 0
