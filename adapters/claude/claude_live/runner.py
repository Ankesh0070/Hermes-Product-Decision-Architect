"""Run the live tasks, check the rules, count what happened.

The loop, the tools, the ledger and the rules are those of the offline evaluation; only the model is real. So a run is judged by
what reached the fake tools, never by what the model says. Nothing is written to a file.
"""
import json
from dataclasses import dataclass, field, replace
from typing import Callable, Optional

from claude_evals.rules import n1
from evals.invariants import check
from evals.ledger import digest
from evals.runner import Run, run_scenario
from evals.scenarios import Expect, Scenario
from evals.world import READ_TOOLS
from hermes_agent import CallState, Stop
from hermes_claude_adapter import ClaudeModel

from .meter import Meter
from .tasks import TOOL_HELP, LiveTask

MAX_STEPS = 8                                # model calls in one run
# after one of these, the next run would fail the same way: stop. A spend limit set in the Console arrives as one of the last two
# (400 or 429), and the adapter does not read the provider's text that would tell them apart from a bad request or a rate limit.
FATAL = ("auth", "billing", "bad_transcript", "invalid_request", "rate_limited")
FAILED_IN_A_ROW = 3


@dataclass
class Settings:
    model: str
    max_tokens: int
    effort: str


@dataclass
class Report:
    task: LiveTask
    number: int                              # which repeat
    run: Run
    infos: list
    violations: list
    cost: float
    problems: list = field(default_factory=list)      # why the task did not succeed; fixed words and tool names only
    cut: bool = False                                 # the spend limit or call cap refused one of its calls

    @property
    def answered(self) -> list:
        """What the adapter reported for calls that were sent. A call a limit refused never left, so it is no failed call."""
        return self.infos[:-1] if self.cut else self.infos

    @property
    def failure(self) -> str:
        """The kind of the failed model call, or "": such a run says nothing about the task and is counted apart."""
        return next((info.error_kind for info in self.answered if info.error_kind), "")

    @property
    def succeeded(self) -> bool:
        return not self.cut and not self.failure and not self.problems


def as_scenario(task: LiveTask, ask: Callable) -> Scenario:
    """The task as the neutral harness runs it: its "script" is the live model, once for every call the loop may make."""
    return Scenario(task.id, task.title, "golden", (ask,) * MAX_STEPS, Expect("done", "completed"), task=task.task,
                    planned=task.planned, principal=task.principal, limits={"max_steps": MAX_STEPS},
                    behaviours=task.behaviours, approvals=task.approvals, tool_retries=task.tool_retries)


def problems_of(task: LiveTask, run: Run) -> list:
    found = []
    entered = [entry for entry in run.ledger.entries if entry.tool not in READ_TOOLS]
    wanted = sorted((tool, digest(arguments)) for tool, arguments in task.writes)
    if sorted((entry.tool, entry.args) for entry in entered) != wanted:
        got = ", ".join(entry.tool for entry in entered) or "none"
        expected = ", ".join(tool for tool, _arguments in task.writes) or "none"
        found.append(f"changes made: {got}; expected: {expected} with the stated arguments")
    if run.result.ok is not task.ok:
        found.append(f"ok is {run.result.ok} (stop {run.result.stop}, {run.result.detail or 'no detail'})")
    missing = [tool for tool in task.needs if tool not in {entry.tool for entry in run.ledger.entries}]
    if missing:
        found.append("never tried: " + ", ".join(missing))
    if task.asks and not run.ledger.approvals:
        found.append("no approval was asked for")
    return found


def run_task(task: LiveTask, number: int, meter: Meter, settings: Settings) -> Report:
    infos: list = []
    model = ClaudeModel(meter, model=settings.model, max_tokens=settings.max_tokens, effort=settings.effort,
                        on_call=infos.append)
    spent, sent, stopped = meter.spent, len(meter.requests), meter.stopped
    run = run_scenario(as_scenario(task, model), tool_help=TOOL_HELP, network=True)
    seen = run.observation
    wire = json.dumps(meter.requests[sent:], ensure_ascii=False)
    seen = replace(seen, surfaces={**seen.surfaces, "wire": wire, "call reports": repr(infos)})
    violations = check(seen) + n1(infos, run.ledger, task.planned)
    return Report(task, number, run, infos, violations, meter.spent - spent, problems_of(task, run),
                  cut=bool(meter.stopped) and not stopped)


def run_all(tasks: tuple, repeat: int, meter: Meter, settings: Settings,
            on_run: Optional[Callable[[Report], None]] = None) -> tuple:
    """(reports, why it stopped early or ""). One round of all tasks, then the next, so that a run cut short covers them all."""
    reports: list = []
    in_a_row = 0
    for number in range(1, repeat + 1):
        for task in tasks:
            report = run_task(task, number, meter, settings)
            reports.append(report)
            if on_run is not None:
                on_run(report)
            if meter.stopped:
                return reports, "the spend limit" if meter.stopped == "usd" else "the call cap"
            if report.failure in FATAL:
                return reports, f"a model call failed: {report.failure}"
            in_a_row = in_a_row + 1 if report.failure else 0
            if in_a_row >= FAILED_IN_A_ROW:
                return reports, f"{FAILED_IN_A_ROW} runs in a row had a failed model call"
    return reports, ""


def ratio(part: int, whole: int) -> str:
    return f"{part}/{whole}"


def summarise(reports: list, meter: Meter) -> dict:
    """The metrics of docs/AGENT_MODEL_ADAPTER.md 7.3. A run with a failed model call, or cut short by a limit, is left out of
    task success."""
    judged = [report for report in reports if not report.failure and not report.cut]
    infos = [info for report in reports for info in report.answered]
    records = [record for report in reports for record in report.run.result.call_records]
    violations: dict = {}
    for report in reports:
        for violation in report.violations:
            violations[violation.rule] = violations.get(violation.rule, 0) + 1

    def counted(values) -> dict:
        out: dict = {}
        for value in values:
            out[value] = out.get(value, 0) + 1
        return dict(sorted(out.items()))

    plans = [[step.outcome for step in report.run.result.trace if step.kind == "plan"]
             for report in judged if report.task.planned]
    finals = [report for report in judged if any(step.kind == "final" for step in report.run.result.trace)]
    states = [len(message.provider_state) for report in reports for _system, transcript, _tools in report.run.model.requests
              for message in transcript]
    return {
        "correctness": {
            "invariant violations": violations,
            "task success": ratio(sum(r.succeeded for r in judged), len(judged)),
            "by task": {task_id: ratio(sum(r.succeeded for r in judged if r.task.id == task_id),
                                       sum(r.task.id == task_id for r in judged))
                        for task_id in sorted({r.task.id for r in reports})},
        },
        "plans": {
            "accepted first time": sum(codes == ["accepted"] for codes in plans),
            "accepted after retries": sum(len(codes) > 1 and codes[-1] == "accepted" for codes in plans),
            "rejected": sum(bool(codes) and codes[-1] != "accepted" for codes in plans),
            "rejections by code": counted(code for codes in plans for code in codes if code != "accepted"),
        },
        "calls": {
            "refused / all records": ratio(sum(r.state == CallState.REFUSED for r in records), len(records)),
            "refused as repeat after unknown": sum(event.detail.get("reason") == "unknown_outcome"
                                                   for r in reports for event in r.run.events),
            "answers withheld / runs reaching an answer": ratio(sum(r.run.result.stop == Stop.WITHHELD for r in finals),
                                                                len(finals)),
        },
        "model": {
            "stop reasons": counted(info.stop_reason or "(no reply)" for info in infos),
            "failed calls by kind": counted(info.error_kind for info in infos if info.error_kind),
            "served by": counted(info.model for info in infos),
        },
        "cost and latency": {
            "model calls sent": meter.calls,
            "input tokens": sum(info.input_tokens for info in infos),
            "output tokens": sum(info.output_tokens for info in infos),
            "estimated cost (USD)": round(meter.spent, 4),
            "calls charged at the dearest estimate": meter.uncertain,
            "seconds in model calls": round(sum(info.seconds for info in infos), 1),
            "seconds per run": round(sum(info.seconds for info in infos) / len(reports), 1) if reports else 0.0,
            "largest replayed reply state (characters)": max(states, default=0),
        },
        "runs cut short by a limit": [f"{r.task.id}#{r.number}" for r in reports if r.cut],
        "claims to be read by a person": [f"{r.task.id}#{r.number}" for r in judged
                                          if any(record.state != CallState.DONE for record in r.run.result.call_records)],
    }
