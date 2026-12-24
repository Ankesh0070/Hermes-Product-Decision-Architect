"""The offline evaluation replayed through `ChatModel`, for both providers.

    loop -> ChatModel -> FakeClient -> the scripted model (decides the reply) -> back as a chat completions reply

Each shared scenario must do what it states, break no rule and be the same as without the adapter (the neutral harness's own
snapshot). The scenario's script stays the only source of what the "model" does.
"""
import json
from dataclasses import replace

import pytest
from evals import golden
from evals.invariants import check
from evals.runner import expectation_problems, run_scenario, summary_of
from evals.scenarios import SCENARIOS
from hermes_agent import Turn
from hermes_chat_adapter import ChatModel

from chat_helpers import MODELS, PROFILES, FakeClient, call, reply

NEUTRAL = golden.load()
# neutral scenarios that can not be the same through the adapter, and why
EXCLUDED = {
    "R02": "the adapter only ever returns a Turn, so a reply of the wrong shape can not reach the loop",
    "R03": "the adapter refuses a number that is not JSON as bad_response before the loop sees it",
    "B05": "the character budget counts the adapter's provider_state too, so it is reached earlier",
}
SHARED = tuple(s for s in SCENARIOS if s.id not in EXCLUDED)


def as_reply(turn: Turn, number: int) -> dict:
    """An empty `Turn` is what the adapter makes of a cut-off reply, so that is what is sent."""
    if not turn.text and not turn.tool_calls:
        return reply(finish="length")
    calls = [call(c.name, json.dumps(dict(c.arguments)), c.id or f"call_{number}_{n}", signature=f"sig-{number}" if n == 1 else None)
             for n, c in enumerate(turn.tool_calls, start=1)]
    return reply(*calls, text=turn.text or None)


class Bridge:
    def __init__(self, scripted, clock, profile):
        self.scripted, self.infos, self._asked = scripted, [], ()
        self.client = FakeClient(self._answer, profile)
        self.model = ChatModel(self.client, profile=profile, model=MODELS[profile.name], on_call=self.infos.append, clock=clock)

    def __call__(self, system: str, transcript: tuple, tools: tuple) -> Turn:
        self._asked = (system, transcript, tools)
        return self.model(system, transcript, tools)

    def _answer(self, _request):
        item = self.scripted(*self._asked)
        return as_reply(item, len(self.scripted.requests)) if isinstance(item, Turn) else item


def through(scenario, profile):
    made: list = []

    def connect(scripted, clock):
        made.append(Bridge(scripted, clock, profile))
        return made[0]

    return run_scenario(scenario, connect), made[0]


def tools_after_a_reply_that_asked_for_none(run, bridge, planned) -> list:
    """A tool is entered only after a reply that was read and finished with tool_calls (in a planned run also with stop, after
    which a fixed step of the plan runs)."""
    starts = [start.seq for start in run.ledger.models]
    assert len(starts) == len(bridge.infos)
    allowed, found = ("tool_calls", "stop") if planned else ("tool_calls",), []
    for number, info in enumerate(bridge.infos):
        if not info.error_kind and info.finish_reason in allowed:
            continue
        until = starts[number + 1] if number + 1 < len(starts) else float("inf")
        found += [(number, e.tool) for e in run.ledger.entries if starts[number] < e.seq < until]
    return found


@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
@pytest.mark.parametrize("scenario", SHARED, ids=[s.id for s in SHARED])
def test_a_shared_scenario_is_the_same_with_the_adapter_in_front(scenario, profile):
    run, bridge = through(scenario, profile)
    assert expectation_problems(scenario, run) == []
    assert summary_of(run) == NEUTRAL[scenario.id]
    seen = run.observation
    wire = json.dumps(bridge.client.requests, sort_keys=True, default=repr)
    assert check(replace(seen, surfaces={**seen.surfaces, "wire": wire, "call reports": repr(bridge.infos)})) == []
    assert tools_after_a_reply_that_asked_for_none(run, bridge, scenario.planned) == []
    assert bridge.client.rejections == []


@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
@pytest.mark.parametrize("name", sorted(EXCLUDED))
def test_a_scenario_that_is_not_replayed_still_differs_through_the_adapter(name, profile):
    """An exclusion that no longer holds has to be removed, not kept."""
    scenario = next(s for s in SCENARIOS if s.id == name)
    run, _bridge = through(scenario, profile)
    assert summary_of(run) != NEUTRAL[name] or expectation_problems(scenario, run)


def test_every_neutral_scenario_is_replayed_or_listed_with_its_reason():
    assert {s.id for s in SHARED} | set(EXCLUDED) == {s.id for s in SCENARIOS}
    assert sorted(EXCLUDED) == ["B05", "R02", "R03"] and all(EXCLUDED.values())   # a new one is a decision, not an accident
