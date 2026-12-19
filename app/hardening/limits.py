"""Safe input limits, in one place so the docs and the tests quote the same numbers."""
import re
from typing import Annotated

from pydantic import AfterValidator, StringConstraints

MAX_BODY_BYTES = 256 * 1024            # whole request body; the largest legitimate body is a few KB
MAX_ID = 2 ** 63 - 1                   # SQLite INTEGER range: anything bigger would crash the query with OverflowError
MAX_COUNT = 10 ** 12                   # numerators / denominators: far above any real cohort, far below overflow
MAX_THRESHOLD = 10 ** 12

LEN_NAME = 200                         # product / metric names
LEN_ACTOR = 120                        # approver / author / reviewer names
LEN_DATE = 32                          # dates stay free text here: the engine validates (and BLOCKs) them
LEN_SHORT = 500                        # cohort, source
LEN_TEXT = 2_000                       # metric definitions, short free text
LEN_LONG = 5_000                       # decision text, rationale, notes
LEN_CONFIRM = 100                      # "APPROVE v123" is the longest legitimate value

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _no_control_chars(value: str) -> str:
    """NUL and other control characters have no business in names or notes (tab / newline / CR are fine)."""
    if _CONTROL.search(value):
        raise ValueError("control characters are not allowed")
    return value


def text(max_length: int):
    """A string capped at max_length with control characters rejected."""
    return Annotated[str, StringConstraints(max_length=max_length), AfterValidator(_no_control_chars)]
