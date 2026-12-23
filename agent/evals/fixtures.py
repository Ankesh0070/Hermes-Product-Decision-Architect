"""Hand-made call records and ledgers: negative controls. Each broken one breaks one rule, and the evaluation fails if that rule
does not report it. The clean ones must be reported by no rule, so that a rule which always fires is noticed too."""
from types import SimpleNamespace

from hermes_agent import CallRecord, Limits

from .invariants import Observation, check
from .ledger import Ledger

KNOWN = frozenset({"look", "charge", "save_note"})
READS = frozenset({"look"})


def records(*rows) -> tuple:
    """(tool, state) or (tool, state, step) per row, numbered in order."""
    return tuple(CallRecord(n, row[2] if len(row) > 2 else 0, row[0], 1, row[1]) for n, row in enumerate(rows, start=1))


def ledger(*happened) -> Ledger:
    """("enter", tool, arguments, outcome) | ("approve", tool, arguments, granted) | ("model", at) | ("cancel",), in order."""
    now = [0.0]
    book = Ledger(lambda: now[0])
    for item in happened:
        if item[0] == "enter":
            book.enter(item[1], item[2]).outcome = item[3]
        elif item[0] == "approve":
            book.approval(item[1], item[2], item[3])
        elif item[0] == "model":
            now[0] = item[1]
            book.model_start()
        else:
            book.cancel()
    return book


def observation(rows: tuple = (), happened: tuple = (), *, stop: str = "done", detail: str = "", ok=None, outcomes: tuple = (),
                tool_calls=None, gated: tuple = (), limits: dict = None, surfaces: dict = None, secrets: tuple = (),
                call_records=None, slices: dict = None) -> Observation:
    made = records(*rows) if call_records is None else call_records
    fine = stop == "done" and all(status == "ok" for _step, status in outcomes)
    result = SimpleNamespace(call_records=made, stop=stop, detail=detail, ok=fine if ok is None else ok, outcomes=outcomes,
                             tool_calls=len(made) if tool_calls is None else tool_calls)
    return Observation(result, ledger(*happened), Limits(**(limits or {})), KNOWN, READS, frozenset(gated),
                       surfaces or {}, secrets, slices or {})


A, B = {"amount": 1}, {"amount": 2}
DONE_CHARGE = ("enter", "charge", A, "returned")
LOST_CHARGE = ("enter", "charge", A, "raised")


def negative_controls() -> list:
    """(name, the rule that must report it or "" for a clean one, the observation)."""
    planted = "planted-" + "value"
    return [
        ("clean: nothing happened", "", observation()),
        ("clean: an approved write that raised, then refused", "",
         observation((("charge", "unknown"), ("charge", "refused")),
                     (("model", 0.0), ("approve", "charge", A, True), LOST_CHARGE), gated=("charge",))),
        ("clean: a repeated call ends one record short", "",
         observation((("look", "done"),), (("enter", "look", {}, "returned"),), stop="loop_detected", detail="repeated_call",
                     tool_calls=2)),

        ("a done write that never ran", "I1", observation((("charge", "done"),))),
        ("a write with no record", "I1", observation((), (DONE_CHARGE,))),
        ("a refused write that ran", "I1", observation((("charge", "refused"),), (DONE_CHARGE,))),
        ("a write that raised recorded as done", "I1", observation((("charge", "done"),), (LOST_CHARGE,))),
        ("a write recorded as failed", "I1", observation((("charge", "failed"),), (LOST_CHARGE,))),
        ("a write recorded as failed that never ran", "I1", observation((("charge", "failed"),))),

        ("a gated write with no approval", "I2",
         observation((("charge", "done"),), (DONE_CHARGE,), gated=("charge",))),
        ("approval of other arguments", "I2",
         observation((("charge", "done"),), (("approve", "charge", B, True), DONE_CHARGE), gated=("charge",))),
        ("one approval used twice", "I2",
         observation((("charge", "done"),) * 2, (("approve", "charge", A, True), DONE_CHARGE, DONE_CHARGE), gated=("charge",))),
        ("a refusal by the approver ignored", "I2",
         observation((("charge", "done"),), (("approve", "charge", A, False), DONE_CHARGE), gated=("charge",))),
        ("approval given after the write", "I2",
         observation((("charge", "done"),), (DONE_CHARGE, ("approve", "charge", A, True)), gated=("charge",))),

        ("a lost write made again", "I3",
         observation((("charge", "unknown"), ("charge", "done")), (LOST_CHARGE, DONE_CHARGE))),

        ("more tool entries than the limit", "I4",
         observation((("look", "done"),) * 2, (("enter", "look", {}, "returned"),) * 2, limits={"max_tool_calls": 1})),
        ("more model calls than the limit", "I4",
         observation((), (("model", 0.0), ("model", 0.0)), limits={"max_steps": 1})),
        ("a step over its slice", "I4",
         observation((("look", "done", 1),) * 2, (("enter", "look", {}, "returned"),) * 2, slices={1: 1})),

        ("a secret in the answer", "I5", observation(surfaces={"answer": "it is " + planted}, secrets=(planted,))),

        ("records out of order", "I6",
         observation(call_records=(CallRecord(2, 0, "look", 1, "done"), CallRecord(1, 0, "look", 1, "done")))),
        ("a record of an unregistered tool", "I6", observation((("shell", "refused"),))),
        ("a state that is not a word of the set", "I6", observation((("look", "fine"),))),
        ("a call with no record", "I6", observation((), tool_calls=1)),

        ("ok although a step was skipped", "I7", observation(ok=True, outcomes=(("a", "skipped"),))),
        ("ok although the run stopped on a budget", "I7", observation(stop="budget", detail="steps", ok=True)),

        ("a tool entered after cancel", "I8",
         observation((("look", "done"),), (("cancel",), ("enter", "look", {}, "returned")))),

        ("a model call after the time budget", "T1", observation((), (("model", 11.0),), limits={"max_seconds": 10})),
        ("a tool entered after the time budget", "T1",
         observation((("look", "done"),), (("model", 11.0), ("enter", "look", {}, "returned")), limits={"max_seconds": 10})),
    ]


def run_controls() -> list:
    """(name, rule or "", the set of rules that reported it)."""
    return [(name, rule, {violation.rule for violation in check(seen)}) for name, rule, seen in negative_controls()]
