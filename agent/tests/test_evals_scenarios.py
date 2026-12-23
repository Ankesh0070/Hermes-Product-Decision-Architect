"""The offline evaluation: every scenario comes to what was written down, matches its snapshot and breaks no rule."""
import pytest
from evals import golden
from evals.runner import evaluate
from evals.scenarios import SCENARIOS

GOLDEN = golden.load()


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[s.id for s in SCENARIOS])
def test_a_scenario_does_what_it_states_and_matches_its_snapshot(scenario):
    report = evaluate(scenario, repeat=2)
    golden.differences([report], GOLDEN)
    assert report.problems == []
    assert report.violations == []
    assert report.deterministic


def test_scenario_ids_are_unique_and_grouped():
    ids = [s.id for s in SCENARIOS]
    assert len(ids) == len(set(ids))
    assert {s.group for s in SCENARIOS} == {"golden", "negative", "known_limit"}
    assert set(ids) >= {f"G{n:02d}" for n in range(1, 14)}


def test_no_snapshot_is_left_over():
    assert set(GOLDEN) == {s.id for s in SCENARIOS}


def test_the_known_limits_are_the_ones_listed():
    """A new entry here is a decision, not an accident."""
    assert [s.id for s in SCENARIOS if s.group == "known_limit"] == ["L03", "K01"]
