"""Checks of what a run did, from its own call records and plan outcomes. Plain data, no I/O, no model call, no tool call.

docs/SELF_VERIFICATION_DESIGN.md is the design; this is its step V1. It only reports: it changes no answer, stop or limit.
It looks at actions and not at what the answer says, so `claims` is always `unchecked` and no status here is ever `verified`.

A refused, failed or withheld call is made good only by a later call of the same tool with the same arguments that returned a
usable result. Nothing here knows what two different calls have in common, so a corrected argument counts as not made good.

The records hold numbers, fixed words and registered tool names: no task, argument, result or model text.
"""
from dataclasses import dataclass
from typing import Callable

from .execution import CallState
from .types import Stop


class VerificationStatus:
    VERIFIED = "verified"                  # not produced yet: it needs claim checks
    FAILED = "failed"
    UNVERIFIED = "unverified"


class ActionsState:
    CLEAN = "clean"
    FAILED = "failed"                      # something required did not happen, or the run did not finish
    UNRESOLVED = "unresolved"              # an effect is not known
    NONE = "none"                          # nothing was to be done


class ClaimsState:
    SUPPORTED = "supported"
    CONTRADICTED = "contradicted"
    UNSUPPORTED = "unsupported"
    UNCHECKED = "unchecked"                # the only one produced yet


class Verdict:
    PASSED = "passed"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"


@dataclass(frozen=True)
class VerificationPolicy:
    """Giving an agent one of these turns the checks on. `enforce` is in the design and is not built."""
    mode: str = "report"

    def __post_init__(self):
        if self.mode != "report":
            raise ValueError('mode is "report": "enforce" is not built yet')


@dataclass(frozen=True)
class CheckRecord:
    n: int
    subject: str                           # call | step | run
    subject_n: int                         # the call's number, the step's position, or 0 for the run
    check: str                             # made_good | effect_known | step_done | finished | verifier
    verdict: str                           # one of Verdict
    code: str = ""                         # a fixed word that says why it did not pass


@dataclass(frozen=True)
class Effect:
    """One call of a tool not listed as read-only that was carried out, or may have been."""
    call_n: int
    step: int
    tool: str
    state: str                             # CallState.DONE or CallState.UNKNOWN


@dataclass(frozen=True)
class Verification:
    status: str                            # one of VerificationStatus
    actions: str                           # one of ActionsState
    claims: str = ClaimsState.UNCHECKED    # one of ClaimsState
    checks: tuple = ()                     # CheckRecord
    effects: tuple = ()                    # Effect: what the application should tell the user about


def not_checked() -> Verification:
    """What is reported when the checks themselves could not run: nothing passed."""
    return Verification(VerificationStatus.UNVERIFIED, ActionsState.UNRESOLVED,
                        checks=(CheckRecord(1, "run", 0, "verifier", Verdict.INCONCLUSIVE, "check_error"),))


def check_run(*, stop: str, records: tuple, signatures: tuple, steps: tuple, outcomes: tuple,
              effectful: Callable[[str], bool]) -> Verification:
    """`records` are the run's CallRecords and `signatures` what each asked for (name and arguments), in the same order; a
    signature is compared and never kept. `steps` are the accepted plan's steps and `outcomes` their (id, status); both are
    empty for a run without a plan. `effectful(tool)`: may this tool have changed something?"""
    if len(records) != len(signatures):
        raise ValueError("every record has one signature")
    checks: list = []

    def add(subject: str, number: int, check: str, verdict: str, code: str = "") -> None:
        checks.append(CheckRecord(len(checks) + 1, subject, number, check, verdict, code))

    finished = stop == Stop.DONE
    add("run", 0, "finished", Verdict.PASSED if finished else Verdict.FAILED, "" if finished else stop)

    unknown: dict = {}                     # signature -> the number of the call whose effect is not known
    last: dict = {}                        # signature -> the last record of it
    for record, signature in zip(records, signatures):
        last[signature] = record
        if record.state == CallState.UNKNOWN:
            unknown.setdefault(signature, record.n)
    for signature, record in last.items():
        if signature in unknown:           # a later refusal to repeat it does not say what happened
            add("call", unknown[signature], "effect_known", Verdict.INCONCLUSIVE, "unknown")
        elif record.state != CallState.DONE:
            add("call", record.n, "made_good", Verdict.FAILED, record.state)
        elif record.withheld:
            add("call", record.n, "made_good", Verdict.FAILED, "withheld")
        else:
            add("call", record.n, "made_good", Verdict.PASSED)

    status_of = dict(outcomes)
    for step in steps:
        status = status_of.get(step.id, "stopped")                       # never reached
        mine = [r for r in records if r.step == step.number]
        if any(r.state == CallState.UNKNOWN for r in mine):
            add("step", step.number, "step_done", Verdict.INCONCLUSIVE, "unknown")
        elif status != "ok":
            add("step", step.number, "step_done", Verdict.FAILED, status)
        elif step.kind == "tool" and not any(r.state == CallState.DONE and not r.withheld for r in mine):
            add("step", step.number, "step_done", Verdict.FAILED, "no_call")
        else:
            add("step", step.number, "step_done", Verdict.PASSED)

    verdicts = {c.verdict for c in checks}
    if Verdict.FAILED in verdicts:
        actions = ActionsState.FAILED
    elif Verdict.INCONCLUSIVE in verdicts:
        actions = ActionsState.UNRESOLVED
    elif records or any(step.kind != "reason" for step in steps):
        actions = ActionsState.CLEAN
    else:
        actions = ActionsState.NONE
    status = VerificationStatus.FAILED if actions == ActionsState.FAILED else VerificationStatus.UNVERIFIED
    effects = tuple(Effect(r.n, r.step, r.tool, r.state) for r in records
                    if r.state in (CallState.DONE, CallState.UNKNOWN) and effectful(r.tool))
    return Verification(status, actions, ClaimsState.UNCHECKED, tuple(checks), effects)


__all__ = ["VerificationPolicy", "Verification", "CheckRecord", "Effect", "VerificationStatus", "ActionsState", "ClaimsState",
           "Verdict", "check_run", "not_checked"]
