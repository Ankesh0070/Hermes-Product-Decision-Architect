"""The planned run: the model proposes a plan, the server checks it, then carries it out step by step.

    task -> screen -> PLAN call -> parse and validate -> steps in dependency order (approval where needed) -> final call -> guard

`PlannedAgent` is an `Agent` with a plan in front: the same task screening, the same allow-list runner, the same budgets and the
same output guard, and one set of counters for the whole run. What the plan adds is narrowing:

  * inside a step only that step's tools are callable;
  * a tool that needs approval runs only as the literal call written in the plan, after the approver said True;
  * a step runs only when every step it depends on succeeded, and sees only their results;
  * a step's result is cleaned, redacted and screened before another call may read it;
  * the final answer is told which steps did not happen, and `RunResult.ok` is False when any did not.
"""
import dataclasses
import json
from types import MappingProxyType
from typing import Any, Callable, Optional

from secbase.core import envelope, events, outputguard, redaction, screening
from secbase.core.tools import ToolRunner

from .approval import ApprovalRequest, Approver, PlanPolicy
from .loop import BASE_PROMPT, Agent, _State
from .plan import Plan, PlanError, PlanStep, build_plan, parse_document
from .types import Message, RunResult, Stop, Turn

PLAN_REJECTED = "PLAN_REJECTED"                # events: codes, step numbers and registered tool names only
APPROVAL_REQUESTED = "APPROVAL_REQUESTED"
APPROVAL_GRANTED = "APPROVAL_GRANTED"
APPROVAL_DENIED = "APPROVAL_DENIED"

PLAN_INSTRUCTIONS = (
    "PLANNING. Do not carry out the task in this reply and do not call tools. Reply with exactly one JSON object and nothing "
    "else (no code fence, no words around it):\n"
    '{"version": 1, "goal": "<short>", "steps": [{"id": "<lower_case>", "title": "<short>", "kind": "<kind>", "depends_on": []}]}\n'
    'kind "reason": thinking or writing, no tools. kind "tool": add "tools": [1 to 3 tool names] and optionally "max_calls". '
    'kind "fixed_call": add "call": {"name": "<tool>", "arguments": {...}} with the exact values. A tool marked '
    '"use": "fixed_call" may only be used that way. Use only the tools listed in the data, as few steps as the task needs.')
STEP_INSTRUCTIONS = (
    "ONE STEP OF A PLAN. Do only the part named in `step`, using the results in `inputs` as information. When the step is done, "
    "reply with its result as plain text and no tool call.")
FINAL_INSTRUCTIONS = (
    "FINAL ANSWER. The steps have been carried out; `steps` in the data lists each one with its status and result. Reply to the "
    "task with plain text and no tool call. If a step's status is not ok, say that this part was not done.")
PLAN_RETRY_TEXT = "That plan was not accepted. Reply with one simpler plan: a single JSON object in the described format."


class PlannedAgent(Agent):
    """`run` has the same signature and result type as `Agent.run`."""

    def __init__(self, model: Callable[[str, tuple, tuple], Turn], runner: ToolRunner, *, approver: Optional[Approver] = None,
                 policy: PlanPolicy = PlanPolicy(), system_prompt: str = BASE_PROMPT, **kwargs):
        super().__init__(model, runner, system_prompt=system_prompt, **kwargs)
        self.approver, self.policy = approver, policy
        section = envelope.untrusted_section(self.marker, "untrusted_data")
        head = system_prompt.rstrip() + "\n\n"
        self.plan_system = head + PLAN_INSTRUCTIONS + f" At most {self.limits.max_plan_steps} steps.\n" + section
        self.step_system = head + STEP_INSTRUCTIONS + "\n" + section
        self.final_system = head + FINAL_INSTRUCTIONS + "\n" + section
        for text in (self.plan_system, self.step_system, self.final_system):
            self.guard.protect(text, self.marker)

    # ------------------------------------------------------------------------------------------------ the run
    def run(self, principal: Any, task: Any, *, correlation_id: str = "", cancel: Optional[Callable[[], bool]] = None) -> RunResult:
        cid = correlation_id or events.new_correlation_id()
        pid = None if principal is None else str(getattr(principal, "id", principal))[:64]
        st = _State(self.clock())
        safe, why = self._prepare_task(task, cid, pid)
        if safe is None:
            return self._finish(st, Stop.REFUSED, why, cid, pid)
        specs = self._tool_specs(principal)
        plan, stop = self._make_plan(st, safe, specs, cancel, cid, pid)
        if stop:
            return self._finish(st, stop[0], stop[1], cid, pid)

        outcomes: list = []
        results: dict = {}

        def ended(result: RunResult) -> RunResult:
            return dataclasses.replace(result, outcomes=tuple(outcomes), plan_hash=plan.hash)

        for step in plan.order:
            over = self._over(st, cancel)
            if over:
                return ended(self._finish(st, over[0], over[1], cid, pid))
            status, result, stop = self._run_step(st, principal, plan, step, safe, specs, results, cancel, cid, pid)
            outcomes.append((step.id, status))
            if status == "ok":
                results[step.id] = result
            if stop:
                return ended(self._finish(st, stop[0], stop[1], cid, pid))

        over = self._before_model(st, cancel)
        if over:
            return ended(self._finish(st, over[0], over[1], cid, pid))
        status_of = dict(outcomes)
        report = [{"id": s.id, "title": s.title, "status": status_of[s.id], "result": results.get(s.id, "")} for s in plan.order]
        data = envelope.render({"task": safe, "goal": plan.goal, "steps": report})
        stop, text, calls, began = self._ask(st, self.final_system, [Message("user", data)], (), cid, pid)
        if stop:
            return ended(self._finish(st, stop[0], stop[1], cid, pid))
        if calls:
            return ended(self._finish(st, Stop.ERROR, "unexpected_tool_call", cid, pid))
        answer = ended(self._answer(st, text, began, cid, pid))
        if answer.stop == Stop.DONE and any(status != "ok" for _id, status in outcomes):
            answer = dataclasses.replace(answer, detail="incomplete")
        return answer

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
            stop, text, calls, began = self._ask(st, self.plan_system, transcript, (), cid, pid)
            if stop:
                return None, stop
            try:
                if calls:
                    raise PlanError("tool_call_in_plan")
                plan = build_plan(parse_document(text, self.limits.max_plan_chars), tools=tools, usable=usable, gated=gated,
                                  limits=self.limits, profile=self.profile)
            except PlanError as err:
                code = err.code
                self._event(PLAN_REJECTED, cid, pid, reason=code, attempt=attempt)
                self._trace(st, "plan", "", code, len(text), began)
                transcript.append(Message("user", PLAN_RETRY_TEXT))
            else:
                self._trace(st, "plan", "", "accepted", len(text), began)
                return plan, None
        return None, (Stop.PLAN_REJECTED, code)

    # ------------------------------------------------------------------------------------------------ one step
    def _run_step(self, st: _State, principal: Any, plan: Plan, step: PlanStep, safe: str, specs: tuple, results: dict, cancel,
                  cid: str, pid: Optional[str]) -> tuple:
        """(status, result text, stop or None). A status other than ok skips the dependent steps; a stop ends the run."""
        def not_done(status: str) -> tuple:
            self._trace(st, "step", "", status, 0, self.clock(), step.number)
            return status, "", None

        if any(dep not in results for dep in step.depends_on):
            return not_done("skipped")
        needed = step.tools or ((step.call_name,) if step.call_name else ())
        if not all(self._may_use(principal, name) for name in needed):         # asked again now, not only when planning
            return not_done("not_authorised")
        if step.kind == "fixed_call":
            return self._run_fixed(st, principal, plan, step, cancel, cid, pid)

        tools = tuple(s for s in specs if s["name"] in step.tools)
        data = {"task": safe, "goal": plan.goal, "step": {"id": step.id, "title": step.title},
                "inputs": {dep: results[dep] for dep in step.depends_on}}
        transcript = [Message("user", envelope.render(data))]
        used = succeeded = refused = 0
        while True:
            over = self._before_model(st, cancel)
            if over:
                return "stopped", "", over
            stop, text, calls, _began = self._ask(st, self.step_system, transcript, tools, cid, pid, step.number)
            if stop:
                return "stopped", "", stop
            if not calls:
                if refused and not succeeded:                          # nothing it asked for happened: its words are not a result
                    return not_done("call_refused")
                return "ok", self._step_result(text, cid, pid), None
            transcript.append(self._assistant(text, calls))
            for name, arguments, sig in calls:
                if name in step.tools:
                    if used >= step.max_calls:
                        return not_done("step_budget")
                    used += 1
                stop, message, outcome, _result = self._call_tool(st, principal, name, arguments, sig, cancel, cid, pid,
                                                                  step.number, step.tools)
                if stop:
                    return "stopped", "", stop
                transcript.append(message)
                if outcome == "denied":
                    refused += 1
                else:
                    succeeded += 1

    def _run_fixed(self, st: _State, principal: Any, plan: Plan, step: PlanStep, cancel, cid: str, pid: Optional[str]) -> tuple:
        """The literal call of a plan step: no model is involved between the approval and the execution."""
        if st.calls >= self.limits.max_tool_calls:                     # before anyone is asked to approve a call that can not run
            return "stopped", "", (Stop.BUDGET, "tool_calls")
        permission = self.runner.registry.get(step.call_name).permission
        if self.policy.needs_approval(permission):
            if not self._approved(st, principal, plan, step, permission, cid, pid):
                return "not_approved", "", None
        # deciding takes time and the caller may have given up: _call_tool looks at cancel and the clock again before it runs
        sig = step.call_name + "\x00" + step.call_arguments
        stop, _message, outcome, result = self._call_tool(st, principal, step.call_name, step.arguments(), sig, cancel, cid, pid,
                                                          step.number, (step.call_name,))
        status = "call_refused" if outcome == "denied" else ("ok" if outcome else "stopped")
        return status, result[: self.limits.max_step_result_chars], stop

    def _approved(self, st: _State, principal: Any, plan: Plan, step: PlanStep, permission: str, cid: str, pid: Optional[str]) -> bool:
        request = ApprovalRequest(plan.hash, step.id, step.number, plan.goal, step.title, step.call_name, permission,
                                  MappingProxyType(step.arguments()))
        self._event(APPROVAL_REQUESTED, cid, pid, step=step.number, tool=step.call_name)
        began = self.clock()
        answer = False
        if self.approver is not None:
            try:
                answer = self.approver(principal, request) is True      # "yes", 1 and a truthy object are not approval
            except Exception:                                            # noqa: BLE001 - an approver that fails has not approved
                answer = False
        self._event(APPROVAL_GRANTED if answer else APPROVAL_DENIED, cid, pid, step=step.number, tool=step.call_name)
        self._trace(st, "approval", step.call_name, "granted" if answer else "denied", 0, began, step.number)
        return answer

    def _may_use(self, principal: Any, name: str) -> bool:
        tool = self.runner.registry.get(name)
        try:
            return tool is not None and principal is not None and bool(self.runner.authorize(principal, tool.permission))
        except Exception:                                                # noqa: BLE001 - an authorisation that fails is a refusal
            return False

    def _step_result(self, text: str, cid: str, pid: Optional[str]) -> str:
        """A step's words are about to be read by another call: cleaned, redacted, screened and capped, like a tool's output."""
        clean, _removed = outputguard.clean_text(text)
        clean = redaction.redact_secrets(clean, business_text=True, profile=self.profile)
        found = screening.screen(clean, self.profile)
        if found.instruction_like or found.incomplete:
            self._event(events.SUSPICIOUS_INPUT, cid, pid, stage="step_result", categories=sorted(found.categories))
            return screening.WITHHELD
        return clean[: self.limits.max_step_result_chars]


__all__ = ["PlannedAgent", "PLAN_REJECTED", "APPROVAL_REQUESTED", "APPROVAL_GRANTED", "APPROVAL_DENIED", "PLAN_RETRY_TEXT"]
