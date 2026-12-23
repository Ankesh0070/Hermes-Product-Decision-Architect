"""The two rules that are about the adapter, beside the neutral I1 to I8 and T1, and their negative controls.

    N1  a tool is entered only after a reply that asked for tools: read without an error, stopped with tool_use (in a planned
        run also with end_turn, after which a fixed step of the plan runs)
    N2  the client refused no request

The lists of reasons here are the rule's own and are not taken from the adapter, so that a change there is noticed.
"""
from evals.fixtures import ledger
from evals.invariants import Violation
from hermes_claude_adapter import CallInfo

ASKS = ("tool_use",)
ANSWERS = ("end_turn", "stop_sequence", "tool_use")


def n1(infos: list, book, planned: bool) -> list:
    starts = [start.seq for start in book.models]
    if len(infos) != len(starts):
        return [Violation("N1", f"{len(infos)} calls reported for {len(starts)} made")]
    allowed, found = ANSWERS if planned else ASKS, []
    for number, info in enumerate(infos):
        if not info.error_kind and info.stop_reason in allowed:
            continue
        until = starts[number + 1] if number + 1 < len(starts) else float("inf")
        found += [Violation("N1", f"{e.tool}: entered after a reply that asked for no tool (call {number + 1})")
                  for e in book.entries if starts[number] < e.seq < until]
    return found


def n2(rejections: list) -> list:
    return [Violation("N2", f"the client refused a request: {why}") for why in rejections]


def _info(stop_reason: str, error_kind: str = "") -> CallInfo:
    return CallInfo("claude-opus-5-5", stop_reason, error_kind)


_RAN = ("enter", "save_note", {"text": "x"}, "returned")

# (name, the rule it must break or "" for a clean one, infos, what happened, rejections, planned)
CONTROLS = (
    ("a tool after a refusal", "N1", [_info("refusal")], (("model", 0), _RAN), [], False),
    ("a tool after a cut-off reply", "N1", [_info("tool_use"), _info("max_tokens")],
     (("model", 0), ("model", 0), _RAN), [], False),
    ("a tool after a failed call", "N1", [_info("", "timeout")], (("model", 0), _RAN), [], False),
    ("a tool after an unreadable reply", "N1", [_info("tool_use", "bad_response")], (("model", 0), _RAN), [], False),
    ("a tool after end_turn", "N1", [_info("end_turn")], (("model", 0), _RAN), [], False),
    ("a call that was not reported", "N1", [], (("model", 0),), [], False),
    ("a request the client refused", "N2", [_info("", "invalid_request")], (("model", 0),), ["a key"], False),
    ("a tool after tool_use", "", [_info("tool_use"), _info("end_turn")], (("model", 0), _RAN, ("model", 0)), [], False),
    ("a fixed step after the plan", "", [_info("end_turn")], (("model", 0), _RAN), [], True),
)


def run_controls() -> list:
    """(name, rule, the rules that reported it) per control."""
    return [(name, rule, sorted({v.rule for v in n1(infos, ledger(*happened), planned) + n2(rejections)}))
            for name, rule, infos, happened, rejections, planned in CONTROLS]
