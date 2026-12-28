"""The planned run: the model proposes a plan, the server checks it, then carries it out step by step.

    task -> screen -> PLAN call -> parse and validate -> steps in dependency order (approval where needed) -> final call -> guard

`PlannedAgent` is an `Agent` with a plan in front: the same task screening, the same allow-list runner, the same budgets and the
same output guard, and one set of counters for the whole run. What the plan adds is narrowing:

  * inside a step only that step's tools are callable;
  * a tool that needs approval runs only as the literal call written in the plan, after the approver said True, and only if
    what is about to run is still the document the approver was asked about (approval.py);
  * under a request id that write is reserved in the journal before the approver is asked, and one the id is not free for is
    refused without asking;
  * a step runs only when every step it depends on succeeded, and sees only their results;
  * a step's result is cleaned, redacted and screened before another call may read it; one that is withheld is not handed on;
  * every copy of a result, a title or the goal into a later call counts against `max_chars`, before that call is made;
  * the final answer is told which steps did not produce a usable result, and `RunResult.ok` is False when any did not.

Under a RequestPolicy (verify.py) the plan's writes are one request's ordered list. Every write is a literal call, the list is on
record before the first of them is sent, one run at a time works on a request id, and `resume` carries out what is left of a
list. What was accepted is never sent again, and a write nothing says the end of is read back and never sent again: until that
read-back or a person settles it, no other write of the request is sent.
"""
import dataclasses
import hashlib
import json
import secrets
from types import MappingProxyType
from typing import Any, Callable, Optional

from secbase.core import envelope, events, outputguard, redaction, screening
from secbase.core.tools import ToolRunner

from .approval import (ApprovalRequest, Approver, PlanApprovalRequest, PlannedWrite, PlanPolicy, approval_payload, binding_of)
from .contracts import ProbeOutcome
from .effects import ALREADY_DONE, BLOCKING, IN_PLACE, NOT_REPEATED, WriteState
from .identity import TENANT_CONFLICT, log_id
from .journal import (NOT_DECLARED, NotNow, RequestConflict, TenantConflict, child_status, list_not_saved,
                      owner_hash)
from .loop import ALREADY_TEXT, BASE_PROMPT, CLAIMS_PROMPT, Agent, _State
from .plan import (VERSION, Plan, PlanError, PlanStep, _check_approval_text, _ordered, arguments_fit, bound_paths, build_plan,
                   intent_arguments, parse_document)
from .types import Message, RunResult, Stop, Turn
from .verify import read_back_budget

PLAN_REJECTED = "PLAN_REJECTED"                # events: codes, step numbers and registered tool names only
APPROVAL_REQUESTED = "APPROVAL_REQUESTED"
APPROVAL_GRANTED = "APPROVAL_GRANTED"
APPROVAL_DENIED = "APPROVAL_DENIED"
APPROVAL_STALE = "APPROVAL_STALE"              # the answer was yes, but what was about to run was no longer what was asked about

PLAN_INSTRUCTIONS = (
    "PLANNING. Do not carry out the task in this reply and do not call tools. Reply with exactly one JSON object and nothing "
    "else (no code fence, no words around it):\n"
    '{"version": 1, "goal": "<short>", "steps": [{"id": "<lower_case>", "title": "<short>", "kind": "<kind>", "depends_on": []}]}\n'
    'kind "reason": thinking or writing, no tools. kind "tool": add "tools": [1 to 3 tool names] and optionally "max_calls". '
    'kind "fixed_call": add "call": {"name": "<tool>", "arguments": {...}} with the exact values. A tool marked '
    '"use": "fixed_call" may only be used that way. Use only the tools listed in the data, as few steps as the task needs.')
APPROVAL_TEXT_INSTRUCTIONS = (
    ' A person reads every "use": "fixed_call" call before it runs: write the goal and the title of such a step on one line, '
    "and copy argument values exactly, never transliterating or replacing a character.")
ASCII_INSTRUCTIONS = " Write the goal, the titles and any wording of your own in plain ASCII."
STEP_INSTRUCTIONS = (
    "ONE STEP OF A PLAN. Do only the part named in `step`, using the results in `inputs` as information. When the step is done, "
    "reply with its result as plain text and no tool call.")
FINAL_INSTRUCTIONS = (
    "FINAL ANSWER. The steps have been carried out; `steps` in the data lists each one with its status and result. Reply to the "
    "task with plain text and no tool call. A step whose status is withheld ran, but its result can not be used: do not say "
    "what it returned or that it was checked. A step whose status is call_failed returned nothing; its effect is unknown, so "
    "claim neither success nor that nothing changed. For any other status that is not ok, say that this part was not completed.")
PLAN_RETRY_TEXT = "That plan was not accepted. Reply with one simpler plan: a single JSON object in the described format."
RESUME_GOAL = "Carry out what is left of this request"        # `resume` has no model, so no goal of its own


def _on_record(record: Any) -> tuple:
    """The PlannedWrite list of a declared request (journal.RequestRecord), from what the journal holds and nothing else."""
    keys = [w.child_write_key for w in record.writes]
    return tuple(PlannedWrite(w.child_write_key, w.tool_name, json.loads(w.arguments), tuple(keys[seq] for seq in w.after))
                 for w in record.writes)


class PlannedAgent(Agent):
    """`run` has the same signature and result type as `Agent.run`."""

    _declares_writes = True

    def __init__(self, model: Callable[[str, tuple, tuple], Turn], runner: ToolRunner, *, approver: Optional[Approver] = None,
                 policy: PlanPolicy = PlanPolicy(), system_prompt: str = BASE_PROMPT, **kwargs):
        super().__init__(model, runner, system_prompt=system_prompt, **kwargs)
        self.approver, self.policy = approver, policy
        self._requests = None if self.verification is None else self.verification.requests
        gated = [n for n in sorted(self.execution.read_only_tools)
                 if (tool := runner.registry.get(n)) is not None and policy.needs_approval(tool.permission)]
        if gated:
            raise ValueError("a tool that needs approval can not be listed as read-only: " + ", ".join(gated))
        section = envelope.untrusted_section(self.marker, "untrusted_data")
        head = system_prompt.rstrip() + "\n\n"
        asked = APPROVAL_TEXT_INSTRUCTIONS + (ASCII_INSTRUCTIONS if policy.approval_text == "ascii" else "")
        self.plan_system = head + PLAN_INSTRUCTIONS + asked + f" At most {self.limits.max_plan_steps} steps.\n" + section
        self.step_system = head + STEP_INSTRUCTIONS + "\n" + section
        self.final_system = head + FINAL_INSTRUCTIONS + ("\n" + CLAIMS_PROMPT if self._claims else "") + "\n" + section
        for text in (self.plan_system, self.step_system, self.final_system):
            self.guard.protect(text, self.marker)

    def _runs_unasked(self, tool: Any) -> bool:
        return tool is not None and not self.policy.needs_approval(tool.permission)

    # ------------------------------------------------------------------------------------------------ the run
    def run(self, principal: Any, task: Any, *, correlation_id: str = "", cancel: Optional[Callable[[], bool]] = None,
            request_id: str = "") -> RunResult:
        of_request, refused = self._of_request(principal, request_id)
        cid = correlation_id or events.new_correlation_id()
        pid = log_id(principal)
        refused = refused or self._held_elsewhere(of_request, cid, pid)
        if refused:
            return self._turn_away(self._begin(principal, cid, pid), refused, cid, pid)
        st = self._begin(principal, cid, pid, of_request)
        try:
            return self._planned(st, principal, task, request_id, cancel, cid, pid)
        finally:
            self._end_lease(st, cid, pid)

    def resume(self, principal: Any, writes: Any = None, *, request_id: str, correlation_id: str = "",
               cancel: Optional[Callable[[], bool]] = None) -> RunResult:
        """Carry out what is left of a declared request. Its write list is read from the journal, so nothing the run that
        declared it held in memory is needed. `writes`, when given, is what the application holds as the list (as
        `on_declared` handed it out) and has to be the one on record. No model is called. What was accepted is not sent
        again. Nor is a write that waits for a step that is no write (a read, reasoning): `resume` runs no such step, so a new
        run is what sends it."""
        if self._requests is None:
            raise ValueError("resume needs a VerificationPolicy with a RequestPolicy")
        if not isinstance(request_id, str) or not request_id:
            raise ValueError("resume needs the request id")
        if writes is not None:
            writes = tuple(writes)
            if not writes or not all(isinstance(w, PlannedWrite) for w in writes):
                raise ValueError("writes is a list of PlannedWrite, the whole of the request's, or None")
        of_request, refused = self._of_request(principal, request_id)
        cid = correlation_id or events.new_correlation_id()
        pid = log_id(principal)
        refused = refused or self._held_elsewhere(of_request, cid, pid)
        if refused:
            return self._turn_away(self._begin(principal, cid, pid), refused, cid, pid)
        st = self._begin(principal, cid, pid, of_request)
        try:
            word, record = self._take_request(st, cid, pid), None
            if not word:
                try:
                    record = self._journal.declared(st.request_key)
                    if record is None:
                        unsaved = list_not_saved(self._journal.request_entries(st.request_key))
                        word = NOT_DECLARED if unsaved else "unknown_request"
                except Exception:                                        # noqa: BLE001
                    self._event(events.INTERNAL_ERROR, cid, pid, stage="agent_journal")
                    word, st.unrecorded = "journal", True
            if word:
                return self._refused(st, word, cid, pid)
            st.resumed = record
            if writes is None:
                writes, st.from_record = _on_record(record), True
            try:
                plan = self._plan_of(principal, writes)
            except PlanError as err:
                self._event(PLAN_REJECTED, cid, pid, reason=err.code, attempt=1)
                return self._verified(st, self._finish(st, Stop.PLAN_REJECTED, err.code, cid, pid), cid, pid)
            return self._carry_out(st, principal, plan, "", (), cancel, cid, pid)
        finally:
            self._end_lease(st, cid, pid)

    def _planned(self, st: _State, principal: Any, task: Any, request_id: str, cancel, cid: str,
                 pid: Optional[str]) -> RunResult:
        safe, why = self._prepare_task(task, cid, pid)
        if safe is None:
            return self._verified(st, self._finish(st, Stop.REFUSED, why, cid, pid), cid, pid)
        st.task = safe
        word = self._take_request(st, cid, pid)
        if word and word != "request_conflict":       # a user who does not hold the request is turned down with the list
            return self._refused(st, word, cid, pid)
        specs = self._tool_specs(principal)
        plan, stop = self._make_plan(st, safe, specs, cancel, cid, pid)
        if stop:
            return self._verified(st, self._finish(st, stop[0], stop[1], cid, pid), cid, pid)
        return self._carry_out(st, principal, plan, safe, specs, cancel, cid, pid, request_id)

    def _carry_out(self, st: _State, principal: Any, plan: Plan, safe: str, specs: tuple, cancel, cid: str,
                   pid: Optional[str], request_id: str = "") -> RunResult:
        """The steps of an accepted plan, and for a run with a task (`safe`) the final answer."""
        outcomes: list = []
        results: dict = {}
        run_id = secrets.token_hex(16)                  # ours, not the caller's correlation id: that one may repeat

        def unfinished() -> tuple:
            status_now = dict(outcomes)
            return tuple((s.number, status_now.get(s.id, "stopped")) for s in plan.order if status_now.get(s.id) != "ok")

        def ended(result: RunResult) -> RunResult:
            st.unfinished = unfinished()
            result = dataclasses.replace(result, outcomes=tuple(outcomes), plan_hash=plan.hash)
            self._journal_unsent(st, plan, dict(outcomes), result.stop, cid, pid)
            st.missing = any(self._only_writes(step) and step.number not in st.journaled for step in plan.order)
            return self._verified(st, result, cid, pid, plan.order)

        if self._requests is not None:
            st.halted = self._declare(st, principal, plan, cid, pid)
            if not st.halted and safe:                     # `resume` was given the list: there is nobody to hand it to
                st.halted = self._hand_out(st, plan, request_id, cid, pid)
            if not st.halted and st.write_plan:
                st.halted = self._take_stock(st, principal, plan, cancel, cid, pid)
            if st.halted:
                return ended(self._finish(st, Stop.REFUSED, st.halted, cid, pid))

        for step in plan.order:
            over = self._over(st, cancel)
            if over:
                return ended(self._finish(st, over[0], over[1], cid, pid))
            self._ask_for_plan(st, principal, plan, step, results, cancel, cid, pid, run_id)
            if step.number in st.settled:                                # nothing is to be sent for this step
                status, stop = st.settled[step.number], None
                result = ALREADY_TEXT if status == "ok" else ""
                self._trace(st, "step", "", status, len(result), self.clock(), step.number)
            else:
                status, result, stop = self._run_step(st, principal, plan, step, safe, specs, results, cancel, cid, pid,
                                                      run_id)
                if not stop:
                    self._halt_after(st, plan, step, cid, pid)
            outcomes.append((step.id, status))
            if status == "ok":
                results[step.id] = result
            if stop:
                return ended(self._finish(st, stop[0], stop[1], cid, pid))

        if not safe:                       # `resume`: the answer is composed from the journal, with no model to write one
            st.unfinished = unfinished()
            answer = ended(self._finish(st, Stop.DONE, "", cid, pid))
            if any(status != "ok" for _id, status in outcomes):
                answer = dataclasses.replace(answer, detail="incomplete")
            return answer

        status_of = dict(outcomes)
        report = [{"id": s.id, "title": s.title, "status": status_of[s.id], "result": results.get(s.id, "")} for s in plan.order]
        st.unfinished = unfinished()
        if self._claims:
            st.given = self._evidence(st, plan, report)
        self._charge(st, {"goal": plan.goal, "steps": report})
        over = self._before_model(st, cancel)
        if over:
            return ended(self._finish(st, over[0], over[1], cid, pid))
        data = envelope.render({"task": safe, "goal": plan.goal, "steps": report})
        transcript = [Message("user", data)]
        while True:                                     # once, unless `enforce` asks for a correction: that call has no tools
            stop, text, calls, began, state = self._ask(st, self.final_system, transcript, (), cid, pid, cancel=cancel)
            if stop:
                return ended(self._finish(st, stop[0], stop[1], cid, pid))
            if calls:
                return ended(self._finish(st, Stop.ERROR, "unexpected_tool_call", cid, pid))
            if not self._enforce:
                answer = ended(self._answer(st, text, began, cid, pid))
                break
            result = self._enforced(st, principal, transcript, text, state, began, cancel, cid, pid)
            if result is not None:
                answer = ended(result)
                break
        if answer.stop == Stop.DONE and any(status != "ok" for _id, status in outcomes):
            answer = dataclasses.replace(answer, detail="incomplete")
        return answer

    def _only_writes(self, step: PlanStep) -> bool:
        """Is this a step that can do nothing but write? Then it needs a write. A step that may also read does not say so."""
        return step.kind == "tool" and bool(step.tools) and all(self._journals(name) for name in step.tools)

    def _journal_unsent(self, st: _State, plan: Plan, status: dict, stop: str, cid: str, pid: Optional[str]) -> None:
        """A write the plan asked for that never reached the loop's one call (no approval, a step skipped, a run that ended)
        is journaled too, as refused or cancelled, so the answer says that it was not carried out."""
        if self._journal is None:
            return
        for step in plan.order:
            if step.kind != "fixed_call":
                continue
            held = step.number in st.ahead                 # reserved, and never reached the loop's one call
            if not held and (step.number in st.journaled or not self._journals(step.call_name)):
                continue
            number = {"call_n": st.calls + 1} if held else {}
            action = self._request_write(st, step.call_name, step.arguments(), step.number, cid, pid)
            if action is None:
                continue
            asked = st.approvals.get(step.number, "")
            if asked and asked != "granted":
                self._settle(action, WriteState.REFUSED, cid, pid, error_class=asked,
                             approval_state="denied" if asked == "denied" else asked, **number)
                continue
            state = WriteState.CANCELLED if stop == Stop.CANCELLED else WriteState.REFUSED
            why = "cancelled" if state == WriteState.CANCELLED else st.halted or status.get(step.id, "stopped")
            why = NOT_DECLARED if st.undeclared else why
            self._settle(action, state, cid, pid, error_class=why if why != "ok" else "stopped",
                         approval_state="" if held and asked == "granted" else "not_asked", **number)

    @staticmethod
    def _evidence(st: _State, plan: Plan, report: list) -> set:
        """Adds to each step of the report the calls behind it, those of the steps it depends on included: id, tool and state,
        never a result. Returns their numbers: the calls the final reply may cite."""
        behind: dict = {}
        for step, entry in zip(plan.order, report):                  # dependency order: what it depends on is known
            mine = {r.n for r in st.records if r.step == step.number}
            behind[step.id] = mine.union(*(behind[dep] for dep in step.depends_on))
            entry["evidence"] = [{"id": f"call_{r.n}", "tool": r.tool, "state": "withheld" if r.withheld else r.state}
                                 for r in st.records if r.n in behind[step.id]]
        return set().union(*behind.values())

    # ------------------------------------------------------------------------------------------------ planning
    def _make_plan(self, st: _State, safe: str, specs: tuple, cancel, cid: str, pid: Optional[str]) -> tuple:
        """(plan, None) or (None, (stop, detail)). Nothing is executed here: the planning call is given no tools."""
        registry = self.runner.registry
        tools = {name: registry.get(name) for name in registry.names}
        gated = frozenset(n for n, t in tools.items() if self.policy.needs_approval(t.permission))
        usable = frozenset(s["name"] for s in specs)
        literal = gated if self._requests is None else gated | {name for name in tools if self._journals(name)}
        listed = [{**s, "use": "fixed_call"} if s["name"] in literal else s for s in specs]
        transcript = [Message("user", envelope.render({"task": safe, "tools": listed}))]
        code = ""
        for attempt in range(1, self.limits.max_plan_retries + 2):
            over = self._before_model(st, cancel)
            if over:
                return None, over
            stop, text, calls, began, _state = self._ask(st, self.plan_system, transcript, (), cid, pid, cancel=cancel)
            if stop:
                return None, stop
            try:
                if calls:
                    raise PlanError("tool_call_in_plan")
                plan = build_plan(parse_document(text, self.limits.max_plan_chars), tools=tools, usable=usable, gated=gated,
                                  limits=self.limits, profile=self.profile, approval_text=self.policy.approval_text)
                self._check_request_plan(plan, tools)
            except PlanError as err:
                code = err.code
                self._event(PLAN_REJECTED, cid, pid, reason=code, attempt=attempt)
                self._trace(st, "plan", "", code, len(text), began)
                if err.final:                       # the run ends: the application asks its user to enter the value again
                    break
                transcript.append(Message("user", PLAN_RETRY_TEXT))
            else:
                self._trace(st, "plan", "", "accepted", len(text), began)
                return plan, None
        return None, (Stop.PLAN_REJECTED, code)

    # ------------------------------------------------------------------------------------------------ a request's writes
    def _writes_of(self, plan: Plan) -> tuple:
        """The steps that write, in the order they are sent."""
        return tuple(s for s in plan.order if s.kind == "fixed_call" and self._journals(s.call_name))

    def _check_request_plan(self, plan: Plan, tools: dict) -> None:
        """What a request's plan has to be, besides an accepted one, before anybody is asked and before anything is sent."""
        if self._requests is None:
            return
        if any(self._journals(name) for step in plan.order if step.kind == "tool" for name in step.tools):
            raise PlanError("undeclared_write")                   # a write the list would not hold
        writes, mode = self._writes_of(plan), self._requests.mode
        if mode == "approve_all_first":                           # a person reads every write, one that runs unasked included
            _check_approval_text(plan.goal, plan.steps, frozenset(s.call_name for s in writes), tools, self.policy.approval_text)
        if mode == "atomic" and writes:
            contract = self._contracts.get(writes[0].call_name)
            if len(writes) != 1 or contract is None or contract.write is None or not contract.write.transactional:
                raise PlanError("atomic_unsupported", final=True)

    def _plan_of(self, principal: Any, writes: tuple) -> Plan:
        """The plan `resume` carries out: the list's writes as literal calls, held to every rule a model's plan is held to."""
        registry = self.runner.registry
        tools = {name: registry.get(name) for name in registry.names}
        gated = frozenset(n for n, t in tools.items() if self.policy.needs_approval(t.permission))
        usable = frozenset(s["name"] for s in self._tool_specs(principal))
        document = {"version": VERSION, "goal": RESUME_GOAL, "steps": [
            {"id": w.child_write_key, "title": w.child_write_key, "kind": "fixed_call",
             "call": {"name": w.tool, "arguments": dict(w.arguments)}} for w in writes]}
        plan = build_plan(document, tools=tools, usable=usable, gated=gated, limits=self.limits, profile=self.profile,
                          approval_text=self.policy.approval_text)
        if not all(self._journals(w.tool) for w in writes):
            raise PlanError("not_a_write")
        # what waits for what is set here: a list's write may wait for more others than a model's step may name
        steps = tuple(dataclasses.replace(s, depends_on=tuple(sorted(w.after))) for s, w in zip(plan.steps, writes))
        _ordered(steps)                                        # raises for a key that is not in the list, and for a cycle
        waits = json.dumps([plan.hash, [[s.id, list(s.depends_on)] for s in steps]])
        plan = Plan(plan.goal, steps, steps, hashlib.sha256(waits.encode("utf-8")).hexdigest())
        self._check_request_plan(plan, tools)
        return plan                        # in the order given: one that is not the order on record is refused as changed

    def _take_request(self, st: _State, cid: str, pid: Optional[str]) -> str:
        """One run at a time works on a request id: "" when this one now does, else why not."""
        if self._requests is None or not st.request_key or st.caller is None:
            return ""
        try:
            return self._journal.lease(st.request_key, st.run_id, owner_key=owner_hash(st.principal_key))
        except Exception:                                        # noqa: BLE001
            self._event(events.INTERNAL_ERROR, cid, pid, stage="agent_journal")
            st.unrecorded = True
            return "journal"

    def _end_lease(self, st: _State, cid: str, pid: Optional[str]) -> None:
        if self._requests is None or not st.request_key:
            return
        try:
            self._journal.end_lease(st.run_id)
        except Exception:                                        # noqa: BLE001 - a restart ends it too
            self._event(events.INTERNAL_ERROR, cid, pid, stage="agent_journal")

    def _refused(self, st: _State, word: str, cid: str, pid: Optional[str]) -> RunResult:
        """The whole request is not carried out, before any step: one fixed word says why."""
        st.halted = word
        return self._verified(st, self._finish(st, Stop.REFUSED, word, cid, pid), cid, pid)

    def _declare(self, st: _State, principal: Any, plan: Plan, cid: str, pid: Optional[str]) -> str:
        """The request's write list on record, with an entry for each write not yet sent, before anything is sent. "" when it
        is, else the word the whole request is refused with."""
        writes = self._writes_of(plan)
        if not writes:
            return ""
        if not st.request_key:
            return "request_id_required"
        if not st.run_recorded or st.caller is None:
            st.unrecorded = True
            return "journal"
        place = {step.id: seq for seq, step in enumerate(writes)}
        behind: dict = {}                                  # step id -> the writes it waits for, directly or through others
        gates: dict = {}                                   # step id -> the steps that are no write, the same way
        for step in _ordered(plan.steps):
            behind[step.id] = set().union(*(behind[dep] | ({dep} if dep in place else set()) for dep in step.depends_on))
            gates[step.id] = set().union(*(gates[dep] | (set() if dep in place else {dep}) for dep in step.depends_on))
        # which such steps a write waits for on its own, not only through a write before it. `resume` has no such step in its
        # plan, so there the record says
        by_id = {step.id: step for step in plan.steps}

        def told(gate: str) -> list:                       # what tells such a step from another; not its wording
            step = by_id[gate]
            return [step.id, step.kind, sorted(step.tools), step.call_name, step.call_arguments,
                    sorted(place[dep] for dep in behind[gate])]

        own = {step.id: gates[step.id] - set().union(*(gates[dep] for dep in behind[step.id])) for step in writes}
        waits = {key: (bool(found), hashlib.sha256(json.dumps(sorted(map(told, found))).encode("utf-8")).hexdigest()
                       if found else "") for key, found in own.items()}
        if st.resumed is not None:
            waits.update({w.child_write_key: (w.needs_step, w.waits_on) for w in st.resumed.writes})
        try:
            listed = []
            for seq, step in enumerate(writes):
                tool = self.runner.registry.get(step.call_name)
                contract = self._contracts.get(step.call_name)
                write = None if contract is None else contract.write
                operation = (write.operation if write else "") or step.call_name
                key, payload = self._intent(st, step.call_name, step.arguments(), contract, operation)
                gated = self.policy.needs_approval(tool.permission) or self._requests.mode == "approve_all_first"
                listed.append({"child_write_key": step.id, "intent_key": key, "payload_key": payload,
                               "tool_name": step.call_name, "operation": operation, "permission": tool.permission,
                               "target": self._target(step.call_name, step.arguments()),
                               "resources": self._written(tool, contract, intent_arguments(tool, step.arguments())),
                               "arguments": step.call_arguments,
                               "after": sorted(place[dep] for dep in behind[step.id]), "call_n": seq + 1,
                               "needs_step": waits[step.id][0], "waits_on": waits[step.id][1],
                               "approval_state": "pending_approval" if gated else "not_required"})
            # the fingerprint holds the tool, operation, target, arguments and roots; `declare` compares the rest
            if st.from_record and [w.payload_key for w in st.resumed.writes] != [g["payload_key"] for g in listed]:
                return "plan_changed"      # what is on record reads as another write today: a tool or its contract changed
            record, made = self._journal.declare(
                run_id=st.run_id, request_key=st.request_key, principal_id=st.principal_key[:64],
                owner_key=owner_hash(st.principal_key), mode=self._requests.mode, writes=tuple(listed))
        except TenantConflict:
            self._event(events.AUTHZ_DENIED, cid, pid, reason="request", why=TENANT_CONFLICT)
            st.denied = TENANT_CONFLICT
            return TENANT_CONFLICT
        except RequestConflict:
            return "request_conflict"
        except NotNow as err:
            return err.word
        except Exception:                                        # noqa: BLE001 - what is not on record is not sent
            self._event(events.INTERNAL_ERROR, cid, pid, stage="agent_journal")
            st.unrecorded = st.undeclared = True
            return "journal"
        st.write_plan = record.digest
        st.after = tuple(tuple(listed_write["after"]) for listed_write in listed)
        for seq, step in enumerate(writes):
            st.child_keys[step.number] = step.id
            st.payloads[step.number] = listed[seq]["payload_key"]
            if seq in made:
                st.ahead[step.number] = made[seq]
                st.journaled.add(step.number)
        return ""

    def _hand_out(self, st: _State, plan: Plan, request_id: str, cid: str, pid: Optional[str]) -> str:
        """The declared list, to the application that wants to keep it. One that can not keep it has nothing sent."""
        if not st.write_plan or self._requests.on_declared is None:
            return ""
        writes = self._writes_of(plan)
        place = {step.id for step in writes}
        behind: dict = {}
        for step in plan.order:
            behind[step.id] = set().union(*(behind[dep] | ({dep} if dep in place else set()) for dep in step.depends_on))
        try:
            self._requests.on_declared(request_id, tuple(
                PlannedWrite(s.id, s.call_name, s.arguments(), tuple(w.id for w in writes if w.id in behind[s.id]))
                for s in writes))
        except Exception:                                        # noqa: BLE001
            self._event(events.INTERNAL_ERROR, cid, pid, stage="agent_declared")
            return "not_saved"
        return ""

    def _take_stock(self, st: _State, principal: Any, plan: Plan, cancel, cid: str, pid: Optional[str]) -> str:
        """Before anything is sent: where each write of the list stands, after reading back those nothing says the end of.
        Settles the steps for which nothing is to be sent. "", or the word the request is refused with."""
        writes = self._writes_of(plan)
        try:
            rows = self._journal.request_entries(st.request_key)
        except Exception:                                        # noqa: BLE001 - what can not be read is not ruled out
            self._event(events.INTERNAL_ERROR, cid, pid, stage="agent_journal")
            st.unrecorded = True
            return "journal"
        found, sent = {}, {}
        for step in writes:
            found[step.number], sent[step.number] = child_status(rows, st.payloads[step.number])
        stuck = self._out_of_reach(st, writes, found)              # it looks at what is not sent, which no read changes
        readable = tuple(self._readable(step.call_name) for step in writes)
        if self.verification.max_probes is None:                   # one seen in place and never sent is read again too
            to_read = tuple("unverified" if found[s.number] == "failed" and not sent[s.number] else found[s.number]
                            for s in writes)
            st.probe_budget = read_back_budget(to_read, st.after, readable, stuck)
        for step in writes:                                        # these hold up the whole list, so they are read first
            if found[step.number] == "blocking":
                found[step.number] = self._read_back(st, principal, step, sent[step.number], cancel, cid, pid)
        blocked = "blocking" in found.values()
        looked = self._read_accepted(st, principal, writes, found, sent, readable, stuck, cancel, cid, pid)
        for place, step in enumerate(writes):
            number, state = step.number, found[step.number]
            if state == "verified":                           # said to be done, from the record
                action = self._request_write(st, step.call_name, step.arguments(), number, cid, pid)
                if action is not None:
                    self._settle(action, WriteState.REFUSED, cid, pid, error_class=ALREADY_DONE, approval_state="not_asked")
                st.settled[number] = "ok"
            elif state != "not_sent" and not sent[number]:    # a run saw it in place: this one says what it finds now
                word = IN_PLACE if looked.get(place) == ProbeOutcome.CONFIRMED_DONE else NOT_REPEATED
                action = self._request_write(st, step.call_name, step.arguments(), number, cid, pid)
                if action is not None:
                    self._settle(action, WriteState.REFUSED, cid, pid, error_class=word, approval_state="not_asked")
                st.settled[number] = "not_confirmed" if word == IN_PLACE else "call_failed"
            elif state != "not_sent":                         # the entry that sent it says what became of it
                st.journaled.add(number)
                st.settled[number] = "call_failed" if state == "failed" else "not_confirmed"
            elif blocked or place in stuck:
                self._refuse_write(st, step, "request_unsettled" if blocked else stuck[place], cid, pid)
                st.settled[number] = "call_refused"
        return ""

    def _out_of_reach(self, st: _State, writes: tuple, found: dict) -> dict:
        """{place in the list: why} for the writes a `resume` can not send: it carries out writes only, so one that waits for
        another kind of step is left for a new run, and so is what waits for that one."""
        stuck: dict = {}
        if st.resumed is None:
            return stuck
        for place, (step, on_record) in enumerate(zip(writes, st.resumed.writes)):
            if found[step.number] != "not_sent":
                continue
            if on_record.needs_step:
                stuck[place] = "run_needed"
            elif stuck.keys() & set(on_record.after):
                stuck[place] = "dependency_open"
        return stuck

    def _read_back(self, st: _State, principal: Any, step: PlanStep, sent: tuple, cancel, cid: str, pid: Optional[str]) -> str:
        """A write sent earlier that nothing says the end of. It is read back once, never sent: "verified" when the read-back
        confirms it, else "blocking". A read-back that does not find it settles nothing: a person does that (reconcile)."""
        contract = self._contracts.get(step.call_name)
        open_ = [e for e in sent if e.current_state in BLOCKING]
        if self._requests.mode == "atomic" and any(e.current_state == WriteState.PARTIALLY_COMPLETED for e in open_):
            return "blocking"             # a tool declared transactional did a part: that is for a person to look at
        for entry in open_:
            if entry.current_state != WriteState.RECONCILIATION_REQUIRED:
                self._settle(entry, WriteState.RECONCILIATION_REQUIRED, cid, pid)
        seen = ProbeOutcome.STILL_UNKNOWN
        if contract is not None and contract.probe is not None:
            seen = self._probe(st, principal, contract, step.arguments(), cancel, cid, pid, step.number,
                               before=step.call_name + "\x00" + step.call_arguments)
        if seen != ProbeOutcome.CONFIRMED_DONE:
            return "blocking"
        now = [self._settle(e, WriteState.VERIFIED, cid, pid, readback="passed", evidence=(("readback", "passed"),))
               for e in open_]
        return "verified" if all(state == WriteState.VERIFIED for state in now) else "blocking"

    def _read_accepted(self, st: _State, principal: Any, writes: tuple, found: dict, sent: dict, readable: tuple,
                       stuck: dict, cancel, cid: str, pid: Optional[str]) -> dict:
        """A write that was accepted and that no read-back has confirmed is read once more, and never sent. Those that others
        wait for are read first, and while a write is going to be sent, the room to read that one back is left. Last come the
        writes a run saw in place and never sent: what a read of one finds is returned, by its place, and verifies nothing."""
        open_ = [place for place, step in enumerate(writes) if readable[place] and (
            found[step.number] == "unverified" or (found[step.number] == "failed" and not sent[step.number]))]
        looked: dict = {}
        waited = {dep for place, step in enumerate(writes) if found[step.number] == "not_sent" for dep in st.after[place]}
        keep = int("blocking" not in found.values() and any(
            readable[place] and place not in stuck and found[step.number] == "not_sent"
            and all(found[writes[dep].number] == "verified" for dep in st.after[place])
            for place, step in enumerate(writes)))
        for place in sorted(open_, key=lambda p: (not sent[writes[p].number], p not in waited)):
            if st.probes + keep >= self._probe_limit(st) or st.calls + 2 * keep >= self.limits.max_tool_calls:
                break
            step = writes[place]
            seen = self._probe(st, principal, self._contracts[step.call_name], step.arguments(), cancel, cid, pid, step.number,
                               before=step.call_name + "\x00" + step.call_arguments)
            if not sent[step.number]:
                looked[place] = seen
                continue
            if seen != ProbeOutcome.CONFIRMED_DONE:      # not found settles nothing: it stays unconfirmed
                continue
            now = [self._settle(e, WriteState.VERIFIED, cid, pid, readback="passed", evidence=(("readback", "passed"),))
                   for e in sent[step.number] if e.current_state == WriteState.ACKNOWLEDGED_UNVERIFIED]
            if all(state == WriteState.VERIFIED for state in now):
                found[step.number] = "verified"
        return looked

    def _readable(self, name: str) -> bool:
        contract = self._contracts.get(name)
        return contract is not None and contract.probe is not None

    def _no_room(self, st: _State, step: PlanStep) -> str:
        """Why a listed write that would have to be read back is not sent now: it could not be read back. "" when it can."""
        if step.number not in st.child_keys or not self._readable(step.call_name):
            return ""
        if st.probes >= self._probe_limit(st):
            return "probes"
        return "tool_calls" if st.calls + 2 > self.limits.max_tool_calls else ""

    def _refuse_write(self, st: _State, step: PlanStep, word: str, cid: str, pid: Optional[str]) -> None:
        """A declared write that is not going to be sent by this run."""
        action = st.ahead.pop(step.number, None)
        if action is not None:
            asked = st.approvals.get(step.number, "")
            self._settle(action, WriteState.REFUSED, cid, pid, error_class=word,
                         approval_state="" if asked == "granted" else asked or "not_asked")

    def _preflight(self, st: _State, principal: Any, step: PlanStep, cancel, ready: bool) -> str:
        """Why this write could not be sent, as far as that can be told before a person is asked; "" when nothing says so.
        The checks that look at the state of things are asked only of a write that is `ready`, with nothing left to wait for:
        for another, what it waits for may be what makes them pass. They are all asked again just before it is sent."""
        tool = self.runner.registry.get(step.call_name)
        if not self._may_use(principal, step.call_name):
            return "not_authorised"
        if not arguments_fit(tool, step.arguments()):
            return "bad_arguments"
        if bound_paths(tool, step.arguments()) is None:
            return "ambiguous_path"
        if step.call_name + "\x00" + step.call_arguments in st.unknown:
            return "unknown_outcome"
        if not ready:
            return ""
        contract = self._contracts.get(step.call_name)
        return self._refused_by_checks(st, principal, step.call_name, contract, step.arguments(),
                                       self._resources(contract, step.arguments()), self._read_only(tool), cancel)

    def _left_out(self, st: _State, principal: Any, plan: Plan, step: PlanStep, results: dict, cancel) -> dict:
        """"approve_all_first": {step number: why} for the writes still to be sent that this run can not send, as far as that can
        be told before a person is asked. `step` is the one about to run."""
        writes = self._writes_of(plan)
        listed = {s.id for s in writes}
        ran = {s.id for s in plan.order[:plan.order.index(step)]}       # the steps before this one have had their turn
        verified = {s.id for s in writes if st.settled.get(s.number) == "ok"}
        going: set = set()                                              # places in the list
        held: dict = {}
        for place, s in enumerate(writes):                              # what a write waits for comes before it in the list
            if s.number in st.settled:
                continue
            if any(dep in ran and dep not in listed and dep not in results for dep in s.depends_on):
                why = "skipped"                                         # a step it waits for has not come through
            elif not all(writes[dep].id in verified or (dep in going and self._readable(writes[dep].call_name))
                         for dep in st.after[place]):                   # it goes only once each of them is verified
                why = "dependency_open"
            else:
                why = self._preflight(st, principal, s, cancel, all(dep in ran or dep in verified for dep in s.depends_on))
            if why:
                held[s.number] = why
            else:
                going.add(place)
        return held

    def _ask_for_plan(self, st: _State, principal: Any, plan: Plan, step: PlanStep, results: dict, cancel, cid: str,
                      pid: Optional[str], run_id: str) -> None:
        """"approve_all_first": one yes for the writes still to be sent that can go, asked when the first of them is about to.
        One that can not go is left unsent, for a later run; it does not keep the others back."""
        if (not st.write_plan or st.plan_asked or self._requests.mode != "approve_all_first"
                or step.number not in st.child_keys or step.number in st.settled):
            return
        writes = self._writes_of(plan)
        held = self._left_out(st, principal, plan, step, results, cancel)
        for s in writes:
            if s.number in held:
                self._refuse_write(st, s, held[s.number], cid, pid)
                st.settled[s.number] = "call_refused"
        pending = [s for s in writes if s.number not in st.settled]
        # where there is no room to send the first of them and read it back, the run stops at it: nobody is asked
        if pending and (st.calls >= self.limits.max_tool_calls or self._no_room(st, pending[0])):
            return
        st.plan_asked = True
        if not pending:
            return
        shown: dict = {}
        began = self.clock()
        for s in pending:
            tool = self.runner.registry.get(s.call_name)
            shown[s.number] = (tool, self._asked_about(principal, plan, s, tool, run_id, self._bound(st)))
            self._event(APPROVAL_REQUESTED, cid, pid, step=s.number, tool=s.call_name)

        def changed() -> bool:
            return any(self.runner.registry.get(s.call_name) is not shown[s.number][0]
                       or self._asked_about(principal, plan, s, shown[s.number][0], run_id, self._bound(st)) != shown[s.number][1]
                       for s in pending)

        answer = False
        if all(payload for _tool, payload in shown.values()):
            request = PlanApprovalRequest(
                self._requests.mode, st.write_plan,
                tuple(self._request_of(st, plan, s, shown[s.number][0], shown[s.number][1]) for s in pending),
                tuple(st.child_keys[s.number] for s in writes if st.settled.get(s.number) in ("ok", "not_confirmed")),
                tuple(st.child_keys[s.number] for s in writes if st.settled.get(s.number) == "call_failed"),
                tuple(st.child_keys[s.number] for s in writes if st.settled.get(s.number) == "call_refused"))
            try:
                answer = self._requests.plan_approver(principal, request) is True
            except Exception:                                            # noqa: BLE001 - an approver that fails has not approved
                answer = False
        stale = answer and changed()
        if stale:
            answer = False
        outcome = "stale" if stale else "granted" if answer else "denied"
        recorded = True
        for s in pending:
            st.approvals[s.number] = outcome
            recorded = self._record_answer(st, s, cid, pid) and recorded
            self._event(APPROVAL_STALE if stale else APPROVAL_GRANTED if answer else APPROVAL_DENIED, cid, pid,
                        step=s.number, tool=s.call_name)
            self._trace(st, "approval", s.call_name, outcome, 0, began, s.number)
        if answer and recorded:
            st.plan_yes = shown
            return
        for s in pending:
            self._refuse_write(st, s, outcome if not answer else "journal", cid, pid)
            st.settled[s.number] = "not_approved" if not answer else "call_refused"

    def _halt_after(self, st: _State, plan: Plan, step: PlanStep, cid: str, pid: Optional[str]) -> None:
        """"approve_all_first": after a write that was not accepted, none of the ones still to go is sent."""
        if not st.write_plan or self._requests.mode != "approve_all_first" or step.number not in st.child_keys:
            return
        try:
            state, sent = child_status(self._journal.request_entries(st.request_key), st.payloads[step.number])
        except Exception:                                        # noqa: BLE001 - what can not be read did not go through
            self._event(events.INTERNAL_ERROR, cid, pid, stage="agent_journal")
            state, sent = "", ()
        if sent and state in ("verified", "unverified"):         # one seen in place was not sent, so was not accepted
            return
        for later in self._writes_of(plan):
            if later.number != step.number and later.number in st.ahead and later.number not in st.settled:
                self._refuse_write(st, later, "request_halted", cid, pid)
                st.settled[later.number] = "call_refused"

    # ------------------------------------------------------------------------------------------------ one step
    def _run_step(self, st: _State, principal: Any, plan: Plan, step: PlanStep, safe: str, specs: tuple, results: dict, cancel,
                  cid: str, pid: Optional[str], run_id: str) -> tuple:
        """(status, result text, stop or None). A status other than ok skips the dependent steps and hands nothing on; a stop
        ends the run."""
        def not_done(status: str) -> tuple:
            self._trace(st, "step", "", status, 0, self.clock(), step.number)
            return status, "", None

        if any(dep not in results for dep in step.depends_on):
            return not_done("skipped")
        needed = step.tools or ((step.call_name,) if step.call_name else ())
        if not all(self._may_use(principal, name) for name in needed):         # asked again now, not only when planning
            return not_done("not_authorised")
        if step.kind == "fixed_call":
            return self._run_fixed(st, principal, plan, step, cancel, cid, pid, run_id)

        tools = tuple(s for s in specs if s["name"] in step.tools)
        data = {"task": safe, "goal": plan.goal, "step": {"id": step.id, "title": step.title},
                "inputs": {dep: results[dep] for dep in step.depends_on}}
        self._charge(st, {key: data[key] for key in ("goal", "step", "inputs")})      # checked before the step's first call
        transcript = [Message("user", envelope.render(data))]
        used = succeeded = refused = withheld = 0
        unmet: set = set()                                  # tools of this step whose last call was refused
        broken: set = set()                                 # read-only tools of this step whose last call failed
        unknown = False                                     # a call may or may not have happened: never a success after it
        unconfirmed = False                                 # a journaled write was accepted and is not read back
        while True:
            over = self._before_model(st, cancel)
            if over:
                return "stopped", "", over
            stop, text, calls, _began, state = self._ask(st, self.step_system, transcript, tools, cid, pid, step.number, cancel)
            if stop:
                return "stopped", "", stop
            if not calls:
                if unknown or broken:                                  # something failed and was not made good
                    return not_done("call_failed")
                if refused and not succeeded:                          # nothing it asked for happened: its words are not a result
                    return not_done("call_refused")
                if unmet:                                              # part of what it needed was refused and never made good
                    return not_done("call_refused")
                if unconfirmed:                                        # nothing that depends on it may take it as done
                    return not_done("not_confirmed")
                if self._only_writes(step) and step.number not in st.journaled:    # words are not a write
                    return not_done("not_written")
                result = self._step_result(text, cid, pid)
                if withheld or result is None:                         # it ran, but what came of it can not be relied on
                    return not_done("withheld")
                return "ok", result, None
            transcript.append(self._assistant(text, calls, state))
            for name, arguments, sig in calls:
                if name in step.tools:
                    if used >= step.max_calls:
                        return not_done("call_failed" if unknown else "step_budget")
                    used += 1
                before, probes = st.calls, st.probes
                stop, message, outcome, _result = self._call_tool(st, principal, name, arguments, sig, cancel, cid, pid,
                                                                  step.number, step.tools, room=step.max_calls - used)
                if stop:
                    return "stopped", "", stop
                used += st.calls - before - 1 - (st.probes - probes)   # retries come out of the step's slice; a probe does not
                transcript.append(message)
                if outcome == "denied":
                    refused += 1
                    if name in step.tools:
                        unmet.add(name)
                elif outcome == "failed":
                    broken.add(name)
                elif outcome == "unknown":
                    unknown = True
                elif outcome == "unconfirmed":
                    unconfirmed = True
                else:
                    succeeded += 1
                    withheld += outcome == "withheld"
                    unmet.discard(name)
                    broken.discard(name)

    def _run_fixed(self, st: _State, principal: Any, plan: Plan, step: PlanStep, cancel, cid: str, pid: Optional[str],
                   run_id: str) -> tuple:
        """The literal call of a plan step: no model is involved between the approval and the execution."""
        if st.calls >= self.limits.max_tool_calls:                     # before anyone is asked to approve a call that can not run
            return "stopped", "", (Stop.BUDGET, "tool_calls")
        short = self._no_room(st, step)                                # it stays unsent, for the next run
        if short:
            return "stopped", "", (Stop.BUDGET, short)
        tool = self.runner.registry.get(step.call_name)
        # checked again now: a path, or the tool itself, may have changed since the plan was accepted
        refuse = "" if arguments_fit(tool, step.arguments()) else "bad_arguments"
        sig = step.call_name + "\x00" + step.call_arguments
        if not refuse and sig in st.unknown:                  # before anyone is asked: it would not be run again
            refuse = "unknown_outcome"
        contract = self._contracts.get(step.call_name)
        if not refuse and self.verification is not None:      # before anyone is asked; _call_tool checks again after
            resources = self._resources(contract, step.arguments())
            refuse = self._refused_by_checks(st, principal, step.call_name, contract, step.arguments(), resources,
                                             self._read_only(tool), cancel)
            if contract is not None and contract.precheck is not None:
                over = self._over(st, cancel)
                if over:
                    return "stopped", "", over
        if not refuse and step.number in st.plan_yes:                 # "approve_all_first": said yes to with the whole list
            then, payload = st.plan_yes[step.number]
            if tool is not then or self._asked_about(principal, plan, step, tool, run_id, self._bound(st)) != payload:
                refuse, st.approvals[step.number] = "stale", "stale"
                self._event(APPROVAL_STALE, cid, pid, step=step.number, tool=step.call_name)
        elif not refuse and self.policy.needs_approval(tool.permission):
            if bound_paths(tool, step.arguments()) is None:           # a link may have appeared since the plan was accepted
                refuse = "ambiguous_path"
            else:
                refuse, ask = self._reserve(st, step, cid, pid)
                if ask:
                    approved = self._approved(st, principal, plan, step, tool, cid, pid, run_id)
                    recorded = self._record_answer(st, step, cid, pid)
                    if not approved:
                        return "not_approved", "", None
                    if st.write_plan and not recorded:   # a declared write does not go on a yes that is not on record
                        refuse = "journal"
        # deciding takes time and the caller may have given up: _call_tool looks at cancel and the clock again before it runs
        stop, _message, outcome, result = self._call_tool(st, principal, step.call_name, step.arguments(), sig, cancel, cid, pid,
                                                          step.number, (step.call_name,), refuse)
        not_done = {"failed": "call_failed", "unknown": "call_failed", "denied": "call_refused",
                    "unconfirmed": "not_confirmed"}
        status = {**not_done, "withheld": "withheld", "": "stopped"}.get(outcome, "ok")
        return status, result[: self.limits.max_step_result_chars], stop

    def _reserve(self, st: _State, step: PlanStep, cid: str, pid: Optional[str]) -> tuple:
        """Under a request id the write is on record before a person is asked about it: that holds the id for it. (the word
        the write is refused with or "", whether to ask a person). Nobody is asked about a write that is refused, or about
        one this request already sent: the journal does not send it again and says what became of it."""
        if st.write_plan and step.number in st.ahead:          # on record since the list was declared
            return "", True
        if not st.request_key or not self._journals(step.call_name):
            return "", True
        action = self._request_write(st, step.call_name, step.arguments(), step.number, cid, pid, reserve=True)
        if action is None:
            return st.denied or "journal", False
        st.ahead[step.number] = action
        if action.approval_state == "not_asked":
            return action.error_class, False
        return "", True

    def _record_answer(self, st: _State, step: PlanStep, cid: str, pid: Optional[str]) -> bool:
        """On the reserved entry, as soon as it is in. False when it could not be written: that stops a declared write, and
        changes nothing else."""
        action = st.ahead.get(step.number)
        if action is None:
            return True
        answer = st.approvals[step.number]
        try:
            self._journal.answered(action.action_id, "approved" if answer == "granted" else answer)
        except Exception:                                        # noqa: BLE001
            self._event(events.INTERNAL_ERROR, cid, pid, stage="agent_journal")
            return False
        return True

    def _request_write(self, st: _State, name: str, arguments: dict, step: int, cid: str, pid: Optional[str],
                       reserve: bool = False):
        """The entry reserved for this step, when there is one."""
        action = st.ahead.pop(step, None)
        if action is not None:
            return action
        return super()._request_write(st, name, arguments, step, cid, pid, reserve)

    def _bound(self, st: _State) -> dict:
        """What an approval is also bound to under a RequestPolicy: the mode and the whole write list."""
        return {"mode": self._requests.mode, "write_plan": st.write_plan} if st.write_plan else {}

    def _asked_about(self, principal: Any, plan: Plan, step: PlanStep, tool: Any, run_id: str, bound: dict) -> str:
        """The document an approval is bound to, built from what would run now; "" when it can not be built. The caller is named
        the way the runner names it (its private `_principal_id`, secbase being in the same repository)."""
        try:
            paths = bound_paths(tool, step.arguments())
            if paths is None:
                return ""
            return approval_payload(run=run_id, principal=str(self.runner._principal_id(principal)), plan_hash=plan.hash,
                                    step_id=step.id, step_number=step.number, goal=plan.goal, title=step.title,
                                    tool=step.call_name, permission=tool.permission, arguments_json=step.call_arguments,
                                    paths=paths, **bound)
        except Exception:                                                # noqa: BLE001 - nothing to bind to is not approval
            return ""

    def _request_of(self, st: _State, plan: Plan, step: PlanStep, tool: Any, payload: str) -> ApprovalRequest:
        return ApprovalRequest(plan.hash, step.id, step.number, plan.goal, step.title, step.call_name, tool.permission,
                               MappingProxyType(step.arguments()), step.call_arguments, payload, binding_of(payload),
                               **self._bound(st))

    def _approved(self, st: _State, principal: Any, plan: Plan, step: PlanStep, tool: Any, cid: str, pid: Optional[str],
                  run_id: str) -> bool:
        payload = self._asked_about(principal, plan, step, tool, run_id, self._bound(st))
        self._event(APPROVAL_REQUESTED, cid, pid, step=step.number, tool=step.call_name)
        began = self.clock()
        answer = False
        if payload and self.approver is not None:
            request = self._request_of(st, plan, step, tool, payload)
            try:
                answer = self.approver(principal, request) is True      # "yes", 1 and a truthy object are not approval
            except Exception:                                            # noqa: BLE001 - an approver that fails has not approved
                answer = False
        # deciding takes time: the tool, the caller or what a path points to may have changed meanwhile
        stale = answer and (self.runner.registry.get(step.call_name) is not tool
                            or self._asked_about(principal, plan, step, tool, run_id, self._bound(st)) != payload)
        if stale:
            answer = False
            self._event(APPROVAL_STALE, cid, pid, step=step.number, tool=step.call_name)
        else:
            self._event(APPROVAL_GRANTED if answer else APPROVAL_DENIED, cid, pid, step=step.number, tool=step.call_name)
        outcome = "stale" if stale else "granted" if answer else "denied"
        st.approvals[step.number] = outcome if self.approver is not None else "no_approver"
        self._trace(st, "approval", step.call_name, outcome, 0, began, step.number)
        return answer

    def _read_only(self, tool: Any) -> bool:
        """A tool a person has to approve is never taken to be read-only, whatever it was listed as."""
        return super()._read_only(tool) and not self.policy.needs_approval(tool.permission)

    def _may_use(self, principal: Any, name: str) -> bool:
        tool = self.runner.registry.get(name)
        try:
            return tool is not None and principal is not None and bool(self.runner.authorize(principal, tool.permission))
        except Exception:                                                # noqa: BLE001 - an authorisation that fails is a refusal
            return False

    @staticmethod
    def _charge(st: _State, copied: dict) -> None:
        """Text produced earlier in the run and about to be sent again, counted at the size it is sent. `_before_model` is what
        then refuses the call."""
        st.chars += len(envelope.render(copied))

    def _step_result(self, text: str, cid: str, pid: Optional[str]) -> Optional[str]:
        """A step's words are about to be read by another call: cleaned, redacted, screened and capped, like a tool's output.
        None when there is nothing that may be handed on."""
        clean, _removed = outputguard.clean_text(text)
        clean = redaction.redact_secrets(clean, business_text=True, profile=self.profile)
        found = screening.screen(clean, self.profile)
        if found.instruction_like or found.incomplete:
            self._event(events.SUSPICIOUS_INPUT, cid, pid, stage="step_result", categories=sorted(found.categories))
            return None
        return clean[: self.limits.max_step_result_chars] if clean.strip() else None


__all__ = ["PlannedAgent", "PLAN_REJECTED", "APPROVAL_REQUESTED", "APPROVAL_GRANTED", "APPROVAL_DENIED", "APPROVAL_STALE",
           "PLAN_RETRY_TEXT"]
