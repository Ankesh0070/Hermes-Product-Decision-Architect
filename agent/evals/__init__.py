"""Offline evaluation of the agent loop: fake tools, a scripted model, a ledger of what really happened, and rules that compare
the two. Provider-neutral: no SDK, no key, no network. See README.md.

    cd agent
    python -m evals
"""
import sys
from pathlib import Path

# From a checkout nothing is installed: the two packages are taken from this repository, as tests/conftest.py does for secbase.
for _name, _source in (("secbase", ("baseline", "src")), ("hermes_agent", ("agent", "src"))):
    try:
        __import__(_name)
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parents[2].joinpath(*_source)))
