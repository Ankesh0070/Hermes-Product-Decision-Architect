"""Only transport.py opens a connection. Nothing reads the environment and no provider SDK is imported."""
import ast
from pathlib import Path

from hermes_chat_adapter import GEMINI, GROQ

SRC = Path(__file__).resolve().parents[1] / "src" / "hermes_chat_adapter"
ALLOWED = {"json", "math", "time", "dataclasses", "typing", "hermes_agent", "secbase"}
TRANSPORT_ONLY = {"http", "ssl", "urllib"}                       # what can reach the network


def imported(path: Path) -> set:
    found = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and not node.level:
            found.add(node.module.split(".")[0])
    return found


def test_only_these_are_imported():
    files = sorted(SRC.glob("*.py"))
    assert len(files) >= 6
    for path in files:
        extra = TRANSPORT_ONLY if path.name == "transport.py" else set()
        assert imported(path) <= ALLOWED | extra, path.name


def test_importing_the_package_does_not_bring_in_the_client():
    text = (SRC / "__init__.py").read_text(encoding="utf-8")
    assert "from .transport" not in text and "import transport" not in text


def test_nothing_reads_a_file_or_the_environment():
    for path in SRC.glob("*.py"):
        names = {node.id for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))) if isinstance(node, ast.Name)}
        assert not names & {"open", "print", "exec", "eval", "__import__", "input"}, path.name


def test_each_endpoint_is_https_on_the_providers_own_host():
    assert GROQ.endpoint == "https://api.groq.com/openai/v1/chat/completions"
    assert GEMINI.endpoint == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    assert (GROQ.key_variable, GEMINI.key_variable) == ("GROQ_API_KEY", "GEMINI_API_KEY")
