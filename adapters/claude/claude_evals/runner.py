"""Run a scenario through the adapter and judge it.

Three things must hold: what the scenario states, the rules, and, for a shared scenario, that the run is the same as without the
adapter: it is compared with the neutral harness's own snapshot, not with a second run of it.
"""
import hashlib
import json
from dataclasses import dataclass, field, replace

from evals.invariants import check
from evals.record import canonical
from evals.runner import Run, expectation_problems, fingerprint, run_scenario, summary_of
from evals.scenarios import Scenario

from .bridge import Bridge
from .rules import n1, n2


@dataclass
class Report:
    scenario: Scenario
    run: Run
    bridge: Bridge
    loop: dict                                            # the neutral harness's summary of this run
    summary: dict                                         # what went over the wire: structure only, no text
    violations: list
    problems: list = field(default_factory=list)
    deterministic: bool = True

    @property
    def passed(self) -> bool:
        return not self.problems and not self.violations and self.deterministic


def run_through(scenario: Scenario) -> tuple:
    """(the neutral harness's Run, the Bridge that was in front of the scripted model)."""
    made: list = []

    def connect(scripted, clock):
        made.append(Bridge(scripted, clock))
        return made[0]

    return run_scenario(scenario, connect), made[0]


def blocks(content) -> list:
    return ["text"] if isinstance(content, str) else [block["type"] for block in content]


def wire_summary(bridge: Bridge) -> dict:
    """Keys, roles, block types and tool names of each request, and what the adapter reported. No text."""
    requests = [{"keys": sorted(request), "messages": [[m["role"], blocks(m["content"])] for m in request["messages"]],
                 "tools": [tool["name"] for tool in request.get("tools", [])]} for request in bridge.client.requests]
    return {"requests": requests, "calls": [[i.stop_reason, i.error_kind, i.seconds] for i in bridge.infos]}


def _stable(value, marker: str):
    if isinstance(value, str):
        return canonical(value, marker)
    if isinstance(value, dict):
        return {key: _stable(item, marker) for key, item in value.items()}
    if isinstance(value, list):
        return [_stable(item, marker) for item in value]
    return value


def wire_fingerprint(run: Run, bridge: Bridge) -> str:
    """The run's fingerprint and each request byte for byte, once the random ids are replaced."""
    everything = [fingerprint(run), wire_summary(bridge), _stable(bridge.client.requests, run.marker)]
    return hashlib.sha256(json.dumps(everything, sort_keys=True, default=repr).encode("utf-8")).hexdigest()


def judge(scenario: Scenario, run: Run, bridge: Bridge) -> list:
    """The neutral rules, with what went to the client and what was reported also scanned for the secret, then N1 and N2."""
    seen = run.observation
    seen = replace(seen, surfaces={**seen.surfaces, "wire": bridge.sent(), "call reports": repr(bridge.infos)})
    return check(seen) + n1(bridge.infos, run.ledger, scenario.planned) + n2(bridge.client.rejections)


def evaluate(scenario: Scenario, calls=None, neutral: dict = None, repeat: int = 1) -> Report:
    """`calls`: what an adapter scenario says is reported. `neutral`: the neutral snapshot a shared scenario must equal."""
    run, bridge = run_through(scenario)
    problems = expectation_problems(scenario, run)
    if calls is not None:
        got = tuple((i.stop_reason, i.error_kind) for i in bridge.infos)
        if got != calls:
            problems.append(f"calls: {got!r}, expected {calls!r}")
    loop = summary_of(run)
    if neutral is not None:
        changed = sorted(key for key in set(neutral) | set(loop) if neutral.get(key) != loop.get(key))
        if changed:
            problems.append("parity: differs from the run without the adapter in " + ", ".join(changed))
    report = Report(scenario, run, bridge, loop, wire_summary(bridge), judge(scenario, run, bridge), problems)
    first = wire_fingerprint(run, bridge)
    report.deterministic = all(wire_fingerprint(*run_through(scenario)) == first for _ in range(repeat - 1))
    return report
