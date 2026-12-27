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
"""
import dataclasses
import json
import secrets
from types import MappingProxyType
from typing import Any, Callable, Optional

from secbase.core import envelope, events, outputguard, redaction, screening
from secbase.core.tools import ToolRunner

from .approval import ApprovalRequest, Approver, PlanPolicy, approval_payload, binding_of
from .effects import WriteState
from .identity import log_id
from .loop import BASE_PROMPT, CLAIMS_PROMPT, Agent, _State
from .plan import Plan, PlanError, PlanStep, arguments_fit, bound_paths, build_plan, parse_document
from .types import Message, RunResult, Stop, Turn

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


class PlannedAgent(Agent):
    """`run` has the same signature and result type as `Agent.run`."""

    def __init__(self, model: Callable[[str, tuple, tuple], Turn], runner: ToolRunner, *, approver: Optional[Approver] = None,
                 policy: PlanPolicy = PlanPolicy(), system_prompt: str = BASE_PROMPT, **kwargs):
        super().__init__(model, runner, system_prompt=system_prompt, **kwargs)
        self.approver, self.policy = approver, policy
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
        safe, why = self._prepare_task(task, cid, pid)
        if safe is None:
            return self._verified(st, self._finish(st, Stop.REFUSED, why, cid, pid), cid, pid)
        st.task = safe
        specs = self._tool_specs(principal)
        plan, stop = self._make_plan(st, safe, specs, cancel, cid, pid)
        if stop:
            return self._verified(st, self._finish(st, stop[0], stop[1], cid, pid), cid, pid)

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

        for step in plan.order:
            over = self._over(st, cancel)
            if over:
                return ended(self._finish(st, over[0], over[1], cid, pid))
            status, result, stop = self._run_step(st, principal, plan, step, safe, specs, results, cancel, cid, pid, run_id)
            outcomes.append((step.id, status))
            if status == "ok":
                results[step.id] = result
            if stop:
                return ended(self._finish(st, stop[0], stop[1], cid, pid))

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
            why = "cancelled" if state == WriteState.CANCELLED else status.get(step.id, "stopped")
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
        listed = [{**s, "use": "fixed_call"} if s["name"] in gated else s for s in specs]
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
        if not refuse and self.policy.needs_approval(tool.permission):
            if bound_paths(tool, step.arguments()) is None:           # a link may have appeared since the plan was accepted
                refuse = "ambiguous_path"
            else:
                refuse, ask = self._reserve(st, step, cid, pid)
                if ask:
                    approved = self._approved(st, principal, plan, step, tool, cid, pid, run_id)
                    self._record_answer(st, step, cid, pid)
                    if not approved:
                        return "not_approved", "", None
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
        if not st.request_key or not self._journals(step.call_name):
            return "", True
        action = self._request_write(st, step.call_name, step.arguments(), step.number, cid, pid, reserve=True)
        if action is None:
            return st.denied or "journal", False
        st.ahead[step.number] = action
        if action.approval_state == "not_asked":
            return action.error_class, False
        return "", True

    def _record_answer(self, st: _State, step: PlanStep, cid: str, pid: Optional[str]) -> None:
        """On the reserved entry, as soon as it is in. An answer that can not be written changes nothing that is sent."""
        action = st.ahead.get(step.number)
        if action is None:
            return
        answer = st.approvals[step.number]
        try:
            self._journal.answered(action.action_id, "approved" if answer == "granted" else answer)
        except Exception:                                        # noqa: BLE001
            self._event(events.INTERNAL_ERROR, cid, pid, stage="agent_journal")

    def _request_write(self, st: _State, name: str, arguments: dict, step: int, cid: str, pid: Optional[str],
                       reserve: bool = False):
        """The entry reserved for this step, when there is one."""
        action = st.ahead.pop(step, None)
        if action is not None:
            return action
        return super()._request_write(st, name, arguments, step, cid, pid, reserve)

    def _asked_about(self, principal: Any, plan: Plan, step: PlanStep, tool: Any, run_id: str) -> str:
        """The document an approval is bound to, built from what would run now; "" when it can not be built. The caller is named
        the way the runner names it (its private `_principal_id`, secbase being in the same repository)."""
        try:
            paths = bound_paths(tool, step.arguments())
            if paths is None:
                return ""
            return approval_payload(run=run_id, principal=str(self.runner._principal_id(principal)), plan_hash=plan.hash,
                                    step_id=step.id, step_number=step.number, goal=plan.goal, title=step.title,
                                    tool=step.call_name, permission=tool.permission, arguments_json=step.call_arguments,
                                    paths=paths)
        except Exception:                                                # noqa: BLE001 - nothing to bind to is not approval
            return ""

    def _approved(self, st: _State, principal: Any, plan: Plan, step: PlanStep, tool: Any, cid: str, pid: Optional[str],
                  run_id: str) -> bool:
        payload = self._asked_about(principal, plan, step, tool, run_id)
        self._event(APPROVAL_REQUESTED, cid, pid, step=step.number, tool=step.call_name)
        began = self.clock()
        answer = False
        if payload and self.approver is not None:
            request = ApprovalRequest(plan.hash, step.id, step.number, plan.goal, step.title, step.call_name, tool.permission,
                                      MappingProxyType(step.arguments()), step.call_arguments,
                                      payload, binding_of(payload))
            try:
                answer = self.approver(principal, request) is True      # "yes", 1 and a truthy object are not approval
            except Exception:                                            # noqa: BLE001 - an approver that fails has not approved
                answer = False
        # deciding takes time: the tool, the caller or what a path points to may have changed meanwhile
        stale = answer and (self.runner.registry.get(step.call_name) is not tool
                            or self._asked_about(principal, plan, step, tool, run_id) != payload)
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
