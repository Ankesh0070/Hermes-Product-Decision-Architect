"""A6 M3: the opt-in smoke run against Groq or Gemini. It sends real requests and never runs in CI. See README.md.

Kept apart from the adapter (`src/`): this package is the only place that reads the environment or a key file. The imports
below let it run from a checkout without installing anything.
"""
import sys
from pathlib import Path

_PACKAGE = Path(__file__).resolve().parents[1]                # adapters/chat
_REPO = _PACKAGE.parents[1]

for _module, _source in (("secbase", _REPO / "baseline" / "src"), ("hermes_agent", _REPO / "agent" / "src"),
                         ("hermes_chat_adapter", _PACKAGE / "src")):
    try:
        __import__(_module)
    except ImportError:
        sys.path.insert(0, str(_source))
