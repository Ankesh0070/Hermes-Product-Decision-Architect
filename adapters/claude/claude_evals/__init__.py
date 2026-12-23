"""The offline evaluation replayed through `ClaudeModel` and the fake client: no SDK, no key, no network. See README.md.

    cd adapters/claude
    python -m claude_evals
"""
import sys
from pathlib import Path

_ADAPTER = Path(__file__).resolve().parents[1]
_REPO = _ADAPTER.parents[1]

# From a checkout nothing is installed. `evals` (in agent/) and the fake client (in tests/) are never installed: always from here.
for _name, _source in (("secbase", _REPO / "baseline" / "src"), ("hermes_agent", _REPO / "agent" / "src"),
                       ("hermes_claude_adapter", _ADAPTER / "src"), ("evals", _REPO / "agent"),
                       ("fake_client", _ADAPTER / "tests")):
    try:
        __import__(_name)
    except ImportError:
        sys.path.insert(0, str(_source))
