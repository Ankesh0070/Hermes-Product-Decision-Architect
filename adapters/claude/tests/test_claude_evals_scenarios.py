"""The evaluation through the adapter: each scenario does what it states, breaks no rule, matches both snapshots."""
import pytest
from claude_evals.__main__ import SNAPSHOT
from claude_evals.runner import evaluate
from claude_evals.scenarios import ADAPTER, EXCLUDED, SHARED
from evals import golden
from evals.scenarios import SCENARIOS

NEUTRAL = golden.load()
STORED = golden.load(SNAPSHOT)


def holds(report):
    golden.differences([report], STORED)
    assert report.problems == []
    assert report.violations == []
    assert report.deterministic


@pytest.mark.parametrize("scenario", SHARED, ids=[s.id for s in SHARED])
def test_a_shared_scenario_is_the_same_with_the_adapter_in_front(scenario):
    holds(evaluate(scenario, neutral=NEUTRAL[scenario.id], repeat=2))


@pytest.mark.parametrize("wanted", ADAPTER, ids=[a.scenario.id for a in ADAPTER])
def test_an_adapter_scenario_does_what_it_states(wanted):
    holds(evaluate(wanted.scenario, calls=wanted.calls, repeat=2))


@pytest.mark.parametrize("name", sorted(EXCLUDED))
def test_a_scenario_that_is_not_replayed_still_differs_through_the_adapter(name):
    """An exclusion that no longer holds has to be removed, not kept."""
    scenario = next(s for s in SCENARIOS if s.id == name)
    report = evaluate(scenario, neutral=NEUTRAL[name])
    assert report.problems


def test_every_neutral_scenario_is_replayed_or_listed_with_its_reason():
    assert {s.id for s in SHARED} | set(EXCLUDED) == {s.id for s in SCENARIOS}
    assert not {s.id for s in SHARED} & set(EXCLUDED)
    assert sorted(EXCLUDED) == ["B05", "R02", "R03"] and all(EXCLUDED.values())   # a new one is a decision, not an accident


def test_the_adapter_scenarios_have_their_own_ids():
    ids = [a.scenario.id for a in ADAPTER]
    assert len(ids) == len(set(ids)) and not set(ids) & {s.id for s in SCENARIOS}
    assert [a.scenario.id for a in ADAPTER if a.scenario.group == "known_limit"] == ["F13"]


def test_every_failure_kind_a_call_can_raise_here_has_a_scenario():
    from hermes_claude_adapter import KINDS
    reported = {kind for a in ADAPTER for _reason, kind in a.calls if kind}
    assert reported == set(KINDS) - {"bad_transcript"}            # the loop never builds a transcript the adapter refuses


def test_no_snapshot_is_left_over():
    assert set(STORED) == {s.id for s in SHARED} | {a.scenario.id for a in ADAPTER}
