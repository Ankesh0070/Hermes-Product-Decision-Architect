"""Tests run from a checkout: the agent and secbase are taken from this repository unless they are already installed."""
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]

for module, source in (("secbase", "baseline/src"), ("hermes_agent", "agent/src")):
    try:
        __import__(module)
    except ImportError:
        sys.path.insert(0, str(REPO / source))
