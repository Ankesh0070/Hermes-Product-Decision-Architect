"""Checks of what a run did, from its own call records, its plan outcomes and what the application's contracts said.
Plain data and fixed rules: no I/O, no model call and no tool call here (the loop makes the calls a contract asks for).

docs/SELF_VERIFICATION_DESIGN.md is the design; this is its steps V1 and V2, and what V3a and V3b add. Nothing here changes a
stop: in `report` nothing does, and in `enforce` the loop acts on what is found (docs/V3B_ENFORCE_DESIGN.md). `check_run` does
not read the answer, so on its own `claims` is `unchecked` and nothing is `verified`; with `require_claims` the answer is checked
(claims.py) and `with_claims` puts the two together.

A refused, failed or withheld read is made good only by a later call of the same tool that returned a usable result and touched
the same resources; where no contract names them, "the same" means the same arguments. A write is made good only by the same
call: another write to the same place says nothing about the first. A call whose outcome is not known is settled only by its
probe. A write that was done and can not be shown to be done as asked (withheld, cut, partial, invalid, not checked) never
passes.

Some checks say what became of an action (`finished`, `made_good`, `effect_known`, `post_check`, `step_done`) and decide
`actions`. The others describe the evidence (`precheck`, `valid`, `complete`, `fresh`) and decide nothing by themselves.

The records hold numbers, fixed words and registered tool names: no task, argument, result, resource name or model text.
"""
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Collection, Mapping, Optional, Sequence

from .composer import LANGUAGES
from .contracts import ProbeOutcome, ToolContract, Verdict
from .execution import CallState
from .identity import FIELD_NAME
from .types import Stop

MAX_PROBES = 32                       # per run, whatever a configuration or a write list asks for
DEFAULT_PROBES = 4                    # per run when none is set, where no write list says more
MAX_CHECK_SECONDS = 60.0
MAX_CLAIMS = 50
MAX_PHRASE = 200                        # one of the server's sentences, or one added word
MAX_CORRECTIONS = 2                     # further model calls for a rejected reply, in `enforce`
ACTION_CHECKS = ("finished", "made_good", "effect_known", "post_check", "step_done")


class VerificationStatus:
    VERIFIED = "verified"                  # only with `require_claims`: confirmed actions and server-written sentences
    FAILED = "failed"
    UNVERIFIED = "unverified"


class ActionsState:
    CLEAN = "clean"
    FAILED = "failed"                      # something required did not happen, or the run did not finish
    UNRESOLVED = "unresolved"              # an effect is not known, or a check of an action could not run
    NONE = "none"                          # nothing was to be done


class ClaimsState:
    SUPPORTED = "supported"
    CONTRADICTED = "contradicted"
    UNSUPPORTED = "unsupported"
    UNCHECKED = "unchecked"                # not checked, or nothing wrong was found in words that can not be backed


class PartState:
    """What became of one part of an answer, derived from its codes. `verified` is only ever a sentence the server wrote."""
    VERIFIED = "verified"                  # the server's sentence, from the records: it can say "not done" or "not known"
    REPORTED = "reported"                  # as far as the cited evidence goes; checked by nothing independent
    DECLARED = "declared"                  # the model says it has not checked
    CONTRADICTED = "contradicted"
    STALE = "stale"
    INCOMPLETE = "incomplete"
    UNSUPPORTED = "unsupported"


class Advice:
    """What a report recommends. In `report` nothing here is carried out; in `enforce` the loop has already acted."""
    NONE = ""                              # claims are not checked, or the run gave no answer
    DELIVER = "deliver"
    LABEL = "label"                        # deliver, saying what is not verified or not done
    CORRECT = "correct"                    # a claim failed: ask the model once more (V3b would)
    SAFE_STOP = "safe_stop"                # a claim failed and no model call is left, or the check broke


@dataclass(frozen=True)
class Wording:
    """The application's own words for what the server says, English by default. The model, the task and a tool result can
    not change one."""
    confirmed: str = "Done and confirmed: {what}."
    reported: str = "The tool reported success, not independently checked: {what}."
    not_done: str = "Not done: {what}."
    not_known: str = "Not known whether this happened: {what}."
    step: str = "Step {n} was not completed: {why}."
    held: str = "A statement was left out: it announces something that is not confirmed."
    nothing: str = "There is no answer to show."
    broken: str = "The answer could not be checked, so it was left out."
    label: str = "Not verified:"            # `enforce`: before a sentence the model says it has not checked
    unverified: str = "I could not verify the answer to this."       # `enforce`: the answer of a safe stop
    more: str = "And {n} more."             # `enforce`: the server's lines beyond the limit
    extra_action_words: tuple = ()          # words of other languages that announce an action
    extra_check_words: tuple = ()           # and that announce a check

    def __post_init__(self):
        for name in ("confirmed", "reported", "not_done", "not_known", "step", "held", "nothing", "broken", "label",
                     "unverified", "more"):
            text = getattr(self, name)
            if not isinstance(text, str) or not text.strip() or len(text) > MAX_PHRASE:
                raise ValueError(f"{name} is a sentence of at most {MAX_PHRASE} characters")
        for name in ("confirmed", "reported", "not_done", "not_known", "step", "more"):
            text = getattr(self, name)
            wanted = {"step": ("{n}", "{why}"), "more": ("{n}",)}.get(name, ("{what}",))
            rest = text
            for field_ in wanted:
                rest = rest.replace(field_, "")
            if "{" in rest or "}" in rest or not all(field_ in text for field_ in wanted):
                raise ValueError(f"{name} holds {' and '.join(wanted)} and no other braces")
        for name in ("extra_action_words", "extra_check_words"):
            words = getattr(self, name)
            if not isinstance(words, tuple) or not all(isinstance(w, str) and w.strip() and len(w) <= MAX_PHRASE for w in words):
                raise ValueError(f"{name} is a tuple of words")


REQUEST_MODES = ("best_effort", "approve_all_first", "atomic")


@dataclass(frozen=True)
class RequestPolicy:
    """A planned run treats a request's writes as one ordered list. Without one, each write is treated by itself.

    Every write has to be a `fixed_call` of the plan, and the whole list is on record before anything is sent. `mode`:
    "best_effort" asks for each write just before it is sent; "approve_all_first" asks once, for the whole list, and stops at
    the first write that is not accepted; "atomic" takes one write, of a tool whose WritePolicy says `transactional`. Nothing
    is ever rolled back.

    The journal keeps the list, each write with its arguments, and `PlannedAgent.resume` carries it out from there. A write
    that would have to be read back is sent only with room to do that (`VerificationPolicy.max_probes`).
    `on_declared(request_id, writes)` is handed it too (approval.PlannedWrite) before anybody is asked, for an application
    that wants its own copy. If it raises, nothing is asked or sent. `plan_approver(principal, PlanApprovalRequest)` is
    required by "approve_all_first"; only True is a yes."""
    mode: str = "best_effort"
    on_declared: Optional[Callable] = None
    plan_approver: Optional[Callable] = None

    def __post_init__(self):
        if self.mode not in REQUEST_MODES:
            raise ValueError(f"mode is one of {', '.join(REQUEST_MODES)}")
        if not all(given is None or callable(given) for given in (self.on_declared, self.plan_approver)):
            raise ValueError("on_declared and plan_approver are functions or None")
        if self.mode == "approve_all_first" and self.plan_approver is None:
            raise ValueError('"approve_all_first" needs a plan_approver')


@dataclass(frozen=True)
class VerificationPolicy:
    """Giving an agent one of these turns the checks on. `report` changes no stop. `enforce` does not deliver an answer that
    fails a claim check; it has to be asked for by name, together with `require_claims`."""
    mode: str = "report"                                  # "report" | "enforce"
    contracts: Mapping = field(default_factory=dict, hash=False)      # tool name -> ToolContract
    # probe calls in one run; they count as tool calls too. A number is the limit as it is. None: DEFAULT_PROBES, and under a
    # RequestPolicy as many as the write list can need (read_back_budget)
    max_probes: Optional[int] = None
    max_check_seconds: float = 5.0                        # one function of a contract
    require_claims: bool = False                          # the final reply is typed parts, and they are checked
    max_claims: int = 20                                  # parts in one reply
    wording: Wording = Wording()
    max_corrections: int = 1                              # read in `enforce` only
    on_escalate: Optional[Callable] = None                # `enforce` only: (principal, Escalation). It can approve nothing
    # an ActionJournal (journal.py): every write is journaled, verified by its WritePolicy, and in `enforce` the answer is
    # composed from the journal, none of it from the model's words
    journal: Any = field(default=None, hash=False, compare=False)
    language: str = "en"                                  # the composed answer's: "en" | "hinglish" | "hi"
    # releasing a request id (Agent.release_request). Both are off until the application names a permission: the first lets a
    # caller release their own request, the second lets an operator record a finding and release one in their tenant
    release_permission: str = ""
    operator_permission: str = ""
    # the one field under which callers name their tenant (secbase's auth.tenant_key). It is read from the Guard that made
    # the runner; an application that builds its runner another way names it here. A run with a request id needs it, or:
    tenant_key: str = ""
    # the tenant of an application that declares it has only one: a caller who names none is of this one, and a caller who
    # names another is turned down. "" declares nothing
    single_tenant: str = ""
    requests: Optional[RequestPolicy] = None              # None: each write by itself

    def __post_init__(self):
        if self.mode not in ("report", "enforce"):
            raise ValueError('mode is "report" or "enforce"')
        if self.mode == "enforce" and self.require_claims is not True:
            raise ValueError('"enforce" needs require_claims=True')
        corrections = self.max_corrections
        if isinstance(corrections, bool) or not isinstance(corrections, int) or not 0 <= corrections <= MAX_CORRECTIONS:
            raise ValueError(f"max_corrections must be a whole number from 0 to {MAX_CORRECTIONS}")
        if self.on_escalate is not None:
            if self.mode != "enforce":
                raise ValueError('on_escalate is called in "enforce" only')
            if not callable(self.on_escalate):
                raise ValueError("on_escalate is a function or None")
        if not isinstance(self.contracts, Mapping) or not all(
                isinstance(name, str) and isinstance(contract, ToolContract) for name, contract in self.contracts.items()):
            raise ValueError("contracts maps a tool name to a ToolContract")
        object.__setattr__(self, "contracts", MappingProxyType(dict(self.contracts)))     # a copy nothing can add to
        probes, seconds = self.max_probes, self.max_check_seconds
        if probes is not None and (isinstance(probes, bool) or not isinstance(probes, int) or not 0 < probes <= MAX_PROBES):
            raise ValueError(f"max_probes must be a whole number from 1 to {MAX_PROBES}")
        # one chain: NaN fails every comparison, so it fails here too
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 < seconds <= MAX_CHECK_SECONDS:
            raise ValueError(f"max_check_seconds must be a finite number above 0 and at most {MAX_CHECK_SECONDS}")
        if not isinstance(self.require_claims, bool):
            raise ValueError("require_claims is True or False")
        parts = self.max_claims
        if isinstance(parts, bool) or not isinstance(parts, int) or not 0 < parts <= MAX_CLAIMS:
            raise ValueError(f"max_claims must be a whole number from 1 to {MAX_CLAIMS}")
        if not isinstance(self.wording, Wording):
            raise ValueError("wording is a Wording")
        if self.journal is not None and not all(
                callable(getattr(self.journal, name, None))
                for name in ("open_run", "close_run", "request", "dispatch", "settle", "claim", "open_actions", "entries",
                             "request_entries", "carried", "reserve", "answered", "held_by_another_tenant")):
            raise ValueError("journal is an ActionJournal or None")
        if self.requests is not None:
            if not isinstance(self.requests, RequestPolicy):
                raise ValueError("requests is a RequestPolicy or None")
            if getattr(self.journal, "durable", False) is not True or not all(
                    callable(getattr(self.journal, name, None))
                    for name in ("lease", "end_lease", "declare", "declared", "run_record", "reservation")):
                raise ValueError("requests needs an ActionJournal that outlasts the process: hermes_store.FileJournal is one")
        key = self.tenant_key
        if not isinstance(key, str) or (key and (key == "id" or not FIELD_NAME.fullmatch(key))):
            raise ValueError("tenant_key is the name of a field, or \"\"")
        single = self.single_tenant
        if not isinstance(single, str) or (single and not single.strip()):
            raise ValueError("single_tenant is the name of the one tenant, or \"\"")
        permissions = (self.release_permission, self.operator_permission)
        if not all(isinstance(name, str) for name in permissions):
            raise ValueError("release_permission and operator_permission are strings")
        if any(permissions) and not all(callable(getattr(self.journal, name, None))
                                        for name in ("reservation", "release", "releases", "confirm_not_sent")):
            raise ValueError("releasing a request id needs an ActionJournal that can")
        if self.language not in LANGUAGES:
            raise ValueError(f"language is one of {', '.join(LANGUAGES)}")


@dataclass(frozen=True)
class CheckRecord:
    n: int
    subject: str                           # call | step | run | part (of the answer)
    subject_n: int                         # the call's number, the step's position, or 0 for the run
    check: str                             # finished | made_good | effect_known | post_check | step_done | verifier, and for
                                           # the evidence: precheck | valid | complete | fresh, and claim for a part
    verdict: str                           # passed | failed | inconclusive
    code: str = ""                         # a fixed word that says why


@dataclass(frozen=True)
class Effect:
    """One call of a tool not listed as read-only that was carried out, or may have been."""
    call_n: int
    step: int
    tool: str
    state: str                             # CallState.DONE or CallState.UNKNOWN: what the call itself told
    probe: str = ""                        # a ProbeOutcome when a probe looked afterwards
    doubt: str = ""                        # why a `done` write is not shown done as asked: withheld|invalid|partial|cut|unchecked


@dataclass(frozen=True)
class Rejection:
    """One final reply that `enforce` did not accept: numbers and fixed words only."""
    attempt: int                           # 1 is the run's first final reply
    failures: tuple                        # (part number, code, PartState); part 0 is the reply as a whole


@dataclass(frozen=True)
class Escalation:
    """What `on_escalate` is given. No argument, result or model text."""
    correlation_id: str
    stop: str
    writes: tuple                          # (call number, registered tool name, outcome) for each thing a write was asked to do
    codes: tuple                           # why replies were not accepted


@dataclass(frozen=True)
class Verification:
    status: str                            # one of VerificationStatus
    actions: str                           # one of ActionsState
    claims: str = ClaimsState.UNCHECKED    # one of ClaimsState
    checks: tuple = ()                     # CheckRecord
    effects: tuple = ()                    # Effect: what the application should tell the user about
    notices: tuple = ()                    # claims.Notice: fixed sentences to show whatever the answer says
    advice: str = Advice.NONE              # one of Advice
    rejections: tuple = ()                 # Rejection, in order: `enforce` only
    corrections: int = 0                   # further model calls made for a rejected reply
    entries: tuple = ()                    # journal.ActionRecord of this run, when there is an action journal
    completion: str = ""                   # an effects.Completion, then; "" without a journal
    claim_signals: tuple = ()           # claim_words codes of the final reply: a signal, nothing more


def read_back_budget(found: Sequence[str], after: Sequence[Sequence[int]], readable: Sequence[bool],
                     stuck: Collection[int] = ()) -> int:
    """How many read-backs a run of a declared write list may make when none is set: one for each write that can be read back
    and is either unconfirmed, or still to be sent with nothing in its way, each write it waits for being verified or one
    this run can confirm. Never fewer than DEFAULT_PROBES, never more than MAX_PROBES. In list order: `found` is
    journal.child_status of each write, `after` the places it waits for (all earlier ones), `readable` whether its tool has a
    probe, `stuck` the places this run will not send."""
    possible: list = []
    for place, state in enumerate(found):
        to_send = state == "not_sent" and place not in stuck and all(
            found[dep] == "verified" or possible[dep] for dep in after[place])
        possible.append(bool(readable[place]) and (state in ("blocking", "unverified") or to_send))
    return min(MAX_PROBES, max(DEFAULT_PROBES, sum(possible)))


@dataclass
class CallNote:
    """What the loop keeps beside one CallRecord for the checks. It holds resource names, which may come from arguments, so it
    never leaves the run."""
    resources: Optional[frozenset] = None  # None: none declared, or it could not be told
    precheck: str = ""                     # the verdict of a precheck that refused the call
    valid: str = ""                        # the verdict of `validate`; "" when there is none for this call
    cut: bool = False                      # the runner shortened the result
    probe: str = ""                        # a ProbeOutcome, for an unknown effect that has a probe
    stale: Optional[str] = None            # None: not tracked; "" still current; "moved" or "aged"
    text: str = ""                         # the result as the model was sent it, kept only when claims are checked


def _doubt(record, note: CallNote) -> tuple:
    """(verdict, code) for a write that was done and is not shown to be done as asked, else ("", "")."""
    if record.state != CallState.DONE:
        return "", ""
    if record.withheld:
        return Verdict.INCONCLUSIVE, "withheld"
    if note.valid == Verdict.FAILED:
        return Verdict.FAILED, "invalid"
    if note.valid == Verdict.PARTIAL:
        return Verdict.INCONCLUSIVE, "partial"
    if note.valid == Verdict.INCONCLUSIVE:
        return Verdict.INCONCLUSIVE, "unchecked"
    if note.cut:
        return Verdict.INCONCLUSIVE, "cut"
    return "", ""


def not_checked() -> Verification:
    """What is reported when the checks themselves could not run: nothing passed."""
    return Verification(VerificationStatus.UNVERIFIED, ActionsState.UNRESOLVED,
                        checks=(CheckRecord(1, "run", 0, "verifier", Verdict.INCONCLUSIVE, "check_error"),))


def with_claims(report: Verification, state: str, claim_checks: tuple, notices: tuple, advice: str) -> Verification:
    """`report` with what was found in the answer. Only confirmed or empty actions, supported claims and a passed claim check
    make `verified`."""
    checks = list(report.checks)
    for number, verdict, code in claim_checks:
        checks.append(CheckRecord(len(checks) + 1, "part", number, "claim", verdict, code))
    passed = any(verdict == Verdict.PASSED for _n, verdict, _c in claim_checks)
    if report.actions == ActionsState.FAILED or state == ClaimsState.CONTRADICTED:
        status = VerificationStatus.FAILED
    elif report.actions in (ActionsState.CLEAN, ActionsState.NONE) and state == ClaimsState.SUPPORTED and passed:
        status = VerificationStatus.VERIFIED
    else:
        status = VerificationStatus.UNVERIFIED
    return Verification(status, report.actions, state, tuple(checks), report.effects, notices, advice)


def check_run(*, stop: str, records: tuple, signatures: tuple, steps: tuple, outcomes: tuple,
              effectful: Callable[[str], bool], notes: tuple = ()) -> Verification:
    """`records` are the run's CallRecords, `signatures` what each asked for (name and arguments) and `notes` what is known about
    each, all in the same order; a signature is compared and never kept. `steps` are the accepted plan's steps and `outcomes`
    their (id, status); both are empty for a run without a plan. `effectful(tool)`: may this tool have changed something?"""
    notes = notes or tuple(CallNote() for _ in records)
    if not len(records) == len(signatures) == len(notes):
        raise ValueError("every record has one signature and one note")
    calls = tuple(zip(records, signatures, notes))
    checks: list = []

    def add(subject: str, number: int, check: str, verdict: str, code: str = "") -> None:
        checks.append(CheckRecord(len(checks) + 1, subject, number, check, verdict, code))

    finished = stop == Stop.DONE
    add("run", 0, "finished", Verdict.PASSED if finished else Verdict.FAILED, "" if finished else stop)

    unknown: dict = {}                     # signature -> the first call whose effect is not known
    for record, signature, note in calls:
        if record.state == CallState.UNKNOWN:
            unknown.setdefault(signature, (record, note))
    for record, note in unknown.values():
        if note.probe == ProbeOutcome.CONFIRMED_DONE:
            add("call", record.n, "effect_known", Verdict.PASSED, note.probe)
        elif note.probe == ProbeOutcome.CONFIRMED_NOT_DONE:
            add("call", record.n, "effect_known", Verdict.FAILED, note.probe)
        else:
            add("call", record.n, "effect_known", Verdict.INCONCLUSIVE, "unknown")

    last: dict = {}                        # what was asked for -> the last call that asked for it
    for record, signature, note in calls:
        if signature in unknown:           # a later refusal to repeat it does not say what happened
            continue
        by_place = note.resources and not effectful(record.tool)
        last[(record.tool, note.resources) if by_place else signature] = (record, note)
    for record, note in last.values():
        judged_here = not effectful(record.tool)          # an effect with a bad result is judged by `post_check` below
        if record.state != CallState.DONE:
            add("call", record.n, "made_good", Verdict.FAILED, record.state)
        elif record.withheld:
            add("call", record.n, "made_good", Verdict.FAILED, "withheld")
        elif judged_here and note.valid == Verdict.FAILED:
            add("call", record.n, "made_good", Verdict.FAILED, "invalid")
        elif judged_here and note.valid == Verdict.INCONCLUSIVE:
            add("call", record.n, "made_good", Verdict.INCONCLUSIVE, "unchecked")
        elif judged_here or not _doubt(record, note)[0]:     # a doubtful write gets no `passed`: see `post_check`
            add("call", record.n, "made_good", Verdict.PASSED)

    for record, _signature, note in calls:
        if note.precheck:
            add("call", record.n, "precheck", note.precheck, "precheck")
        if note.valid:
            ok = note.valid in (Verdict.PASSED, Verdict.PARTIAL)
            add("call", record.n, "valid", Verdict.PASSED if ok else note.valid,
                "" if ok else ("invalid" if note.valid == Verdict.FAILED else "unchecked"))
        if note.cut or note.valid == Verdict.PARTIAL:
            add("call", record.n, "complete", Verdict.FAILED, "cut" if note.cut else "partial")
        if note.stale is not None:
            add("call", record.n, "fresh", Verdict.FAILED if note.stale else Verdict.PASSED, note.stale)
        # done, but not shown to be done as asked: nothing later repairs that. A withheld one is under `made_good` already
        if effectful(record.tool) and not record.withheld and _doubt(record, note)[0]:
            add("call", record.n, "post_check", *_doubt(record, note))

    status_of = dict(outcomes)
    for step in steps:
        status = status_of.get(step.id, "stopped")                       # never reached
        mine = [(r, n) for r, _s, n in calls if r.step == step.number]
        probes = [n.probe for r, n in mine if r.state == CallState.UNKNOWN]
        doubts = [_doubt(r, n) for r, n in mine if effectful(r.tool)]
        if ProbeOutcome.CONFIRMED_NOT_DONE in probes:
            add("step", step.number, "step_done", Verdict.FAILED, ProbeOutcome.CONFIRMED_NOT_DONE)
        elif any(p != ProbeOutcome.CONFIRMED_DONE for p in probes):
            add("step", step.number, "step_done", Verdict.INCONCLUSIVE, "unknown")
        elif (Verdict.FAILED, "invalid") in doubts:
            add("step", step.number, "step_done", Verdict.FAILED, "invalid")
        elif probes and status == "call_failed":             # the call seemed to fail; the probe says the effect is there
            if step.kind == "fixed_call":                    # the step is that one call
                add("step", step.number, "step_done", Verdict.PASSED, ProbeOutcome.CONFIRMED_DONE)
            else:                                            # the step may have had more to do
                add("step", step.number, "step_done", Verdict.INCONCLUSIVE, "call_failed")
        elif status != "ok":
            add("step", step.number, "step_done", Verdict.FAILED, status)
        elif any(verdict for verdict, _code in doubts):
            add("step", step.number, "step_done", Verdict.INCONCLUSIVE, next(code for verdict, code in doubts if verdict))
        elif step.kind == "tool" and not any(
                r.state == CallState.DONE and not r.withheld and n.valid not in (Verdict.FAILED, Verdict.INCONCLUSIVE)
                for r, n in mine):
            add("step", step.number, "step_done", Verdict.FAILED, "no_call")
        else:
            add("step", step.number, "step_done", Verdict.PASSED)

    verdicts = {c.verdict for c in checks if c.check in ACTION_CHECKS}
    if Verdict.FAILED in verdicts:
        actions = ActionsState.FAILED
    elif Verdict.INCONCLUSIVE in verdicts:
        actions = ActionsState.UNRESOLVED
    elif records or any(step.kind != "reason" for step in steps):
        actions = ActionsState.CLEAN
    else:
        actions = ActionsState.NONE
    status = VerificationStatus.FAILED if actions == ActionsState.FAILED else VerificationStatus.UNVERIFIED
    effects = tuple(Effect(r.n, r.step, r.tool, r.state, n.probe, _doubt(r, n)[1]) for r, _s, n in calls
                    if r.state in (CallState.DONE, CallState.UNKNOWN) and effectful(r.tool))
    return Verification(status, actions, ClaimsState.UNCHECKED, tuple(checks), effects)


__all__ = ["VerificationPolicy", "Verification", "Wording", "Advice", "with_claims", "PartState", "Rejection", "Escalation",
           "MAX_CORRECTIONS", "CheckRecord", "Effect", "CallNote", "VerificationStatus", "ActionsState",
           "ClaimsState", "Verdict", "check_run", "not_checked", "ACTION_CHECKS", "MAX_PROBES", "MAX_CHECK_SECONDS", "MAX_CLAIMS"]
