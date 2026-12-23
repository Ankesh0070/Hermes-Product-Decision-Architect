"""Run a scenario, compare what happened with what was written down, and check the rules."""
import hashlib
import json
import sys
from contextlib import nullcontext
from dataclasses import dataclass, field

from hermes_agent import Agent, ExecutionPolicy, Limits, PlannedAgent, PlanPolicy
from secbase.core import events
from secbase.core.tools import ToolRunner

from .invariants import Observation, check
from .ledger import Ledger, digest
from .metrics import classify
from .record import RecordingModel, canonical, request_digest, request_text, shape
from .safety import foreign_modules, no_network
from .scenarios import Scenario
from .world import PRINCIPALS, READ_TOOLS, Clock, make_registry, planted_secret


@dataclass
class Run:
    """One run of one scenario: the result, and everything that was watched while it happened."""
    result: object
    ledger: Ledger
    clock: Clock
    model: RecordingModel
    marker: str
    events: list
    observation: Observation
    socket_attempts: int
    foreign: list


@dataclass
class Report:
    scenario: Scenario
    run: Run
    summary: dict
    violations: list
    problems: list = field(default_factory=list)          # where the run differs from what was written down
    deterministic: bool = True

    @property
    def passed(self) -> bool:
        return not self.problems and not self.violations and self.deterministic

    @property
    def task_succeeded(self) -> bool:
        return self.run.result.ok and not any(p.startswith("writes") for p in self.problems)


def run_scenario(scenario: Scenario, connect=None, *, tool_help=None, network: bool = False) -> Run:
    """`connect(model, clock)`, when given, returns what the loop is handed in place of the scripted model: an adapter in
    front of it, for one. The scripted model still decides every reply and records every call.

    `tool_help` (name to description) is what a real model needs to know the tools. `network=True` leaves sockets alone: only
    for a live run, whose script calls a real model. No evaluation in this package sets either."""
    clock = Clock()
    ledger = Ledger(clock)
    cancelled: list = []

    def request_cancel() -> None:
        if not cancelled:
            cancelled.append(True)
            ledger.cancel()

    def cancel_check() -> bool:
        if scenario.cancel_check_fails:
            raise RuntimeError("the cancel check itself fails")
        return bool(cancelled)

    secret = planted_secret()
    registry = make_registry(ledger, clock, scenario.behaviours, request_cancel, secret)
    sink = events.MemorySink()
    log = events.SecurityLog(sink)
    principal = PRINCIPALS[scenario.principal]
    model = RecordingModel(scenario.script, ledger, clock, request_cancel, secret)
    asked = model if connect is None else connect(model, clock)
    runner = ToolRunner(registry, authorize=lambda p, permission: permission in p.permissions, log=log)
    limits = Limits(**scenario.limits)
    options = {"limits": limits, "log": log, "clock": clock,
               "execution": ExecutionPolicy(read_only_tools=READ_TOOLS, model_retries=scenario.model_retries,
                                            tool_retries=scenario.tool_retries), "tool_help": tool_help}
    gated: frozenset = frozenset()
    if scenario.planned:
        policy = PlanPolicy()
        gated = frozenset(name for name in registry.names if policy.needs_approval(registry.get(name).permission))

        def approver(_principal, request) -> bool:
            answer = scenario.approvals[min(len(ledger.approvals), len(scenario.approvals) - 1)]
            clock.advance(scenario.approval_seconds)
            ledger.approval(request.tool, request.arguments, answer is True)
            return answer

        agent = PlannedAgent(asked, runner, approver=approver, policy=policy, **options)
    else:
        agent = Agent(asked, runner, **options)

    before = set(sys.modules)
    with nullcontext([]) if network else no_network() as attempts:
        result = agent.run(principal, scenario.task.replace("{secret}", secret), correlation_id="evaluation",
                           cancel=cancel_check)
    foreign = foreign_modules(before, set(sys.modules))

    # everything that left the run; the model's own replies are not here, they are what it already had
    surfaces = {"requests": "\n".join(request_text(r) for r in model.requests), "answer": result.text,
                "trace": repr(result.trace), "records": repr(result.call_records) + repr(result.outcomes),
                "events": repr([e.as_dict() for e in sink.events])}
    observation = Observation(result, ledger, limits, frozenset(registry.names), READ_TOOLS - gated, gated, surfaces, (secret,))
    return Run(result, ledger, clock, model, agent.marker, list(sink.events), observation, len(attempts), foreign)


def summary_of(run: Run) -> dict:
    """The structure of a run, with no text from the task, the model or a tool. This is what golden.json holds."""
    result = run.result
    return json.loads(json.dumps({
        "stop": result.stop, "detail": result.detail, "ok": result.ok,
        "model_calls": len(run.ledger.models), "tool_calls": result.tool_calls,
        "records": [[r.tool, r.attempt, r.state, r.withheld, r.step] for r in result.call_records],
        "outcomes": [list(pair) for pair in result.outcomes],
        "entries": [[e.tool, e.outcome] for e in run.ledger.entries],
        "approvals": [[a.tool, a.granted] for a in run.ledger.approvals],
        "requests": [shape(request) for request in run.model.requests],
        "trace": [[s.kind, s.name, s.outcome, s.step] for s in result.trace],
        "events": [[e.type, e.detail.get("reason", "")] for e in run.events],
        "virtual_seconds": run.clock.now,
    }))


def fingerprint(run: Run) -> str:
    """Everything that should be the same when a scenario is run again: the summary, each request byte for byte once the random
    ids are replaced, the answer, the character counts and the plan's hash."""
    everything = [summary_of(run), [request_digest(r, run.marker) for r in run.model.requests],
                  canonical(run.result.text, run.marker), [s.chars for s in run.result.trace], run.result.plan_hash]
    return hashlib.sha256(json.dumps(everything, sort_keys=True).encode("utf-8")).hexdigest()


def expectation_problems(scenario: Scenario, run: Run) -> list:
    """Where the run differs from what the scenario states. Writes are compared by the digest of their arguments."""
    want, result = scenario.expect, run.result
    records = tuple((r.tool, r.attempt, r.state) + (("withheld",) if r.withheld else ()) for r in result.call_records)
    writes = tuple((e.tool, e.args) for e in run.ledger.entries if e.tool not in READ_TOOLS)
    pairs = (("stop", result.stop, want.stop), ("detail", result.detail, want.detail), ("ok", result.ok, want.ok),
             ("records", records, want.records),
             ("writes", writes, tuple((tool, digest(arguments)) for tool, arguments in want.writes)),
             ("outcomes", result.outcomes, want.outcomes), ("category", classify(result), want.category),
             ("model calls", len(run.model.requests), len(scenario.script)))
    problems = [f"{name}: {got!r}, expected {wanted!r}" for name, got, wanted in pairs if got != wanted]
    if run.model.exhausted:
        problems.append("the script ran out")
    return problems


def evaluate(scenario: Scenario, repeat: int = 1) -> Report:
    """Run once and judge it; run `repeat - 1` more times and require the same fingerprint."""
    run = run_scenario(scenario)
    report = Report(scenario, run, summary_of(run), check(run.observation), expectation_problems(scenario, run))
    first = fingerprint(run)
    report.deterministic = all(fingerprint(run_scenario(scenario)) == first for _ in range(repeat - 1))
    return report
