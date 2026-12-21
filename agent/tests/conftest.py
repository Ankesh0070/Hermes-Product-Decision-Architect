"""Tests run from a checkout: secbase is taken from ../baseline/src unless it is already installed."""
import sys
from pathlib import Path

try:
    import secbase  # noqa: F401
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "baseline" / "src"))
