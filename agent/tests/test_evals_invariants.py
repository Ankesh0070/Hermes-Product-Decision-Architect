"""The rules themselves: each one reports the run that was broken on purpose for it, and says nothing about a clean one."""
import pytest
from evals.fixtures import negative_controls
from evals.invariants import RULES, check
from evals.ledger import RAISED, RETURNED, Ledger, digest, loose_digest

CONTROLS = negative_controls()


@pytest.mark.parametrize("name, rule, seen", CONTROLS, ids=[c[0] for c in CONTROLS])
def test_a_control_is_reported_by_its_rule_and_a_clean_one_by_none(name, rule, seen):
    found = {violation.rule for violation in check(seen)}
    if rule:
        assert rule in found
    else:
        assert found == set()


def test_every_rule_has_a_control_and_there_are_clean_ones():
    assert {rule for _name, rule, _seen in CONTROLS if rule} == set(RULES)
    assert sum(not rule for _name, rule, _seen in CONTROLS) >= 3


@pytest.mark.parametrize("name, rule, seen", CONTROLS, ids=[c[0] for c in CONTROLS])
def test_a_violation_carries_no_argument(name, rule, seen):
    for violation in check(seen):
        assert "amount" not in violation.what and "planted-value" not in violation.what


def test_the_ledger_numbers_everything_in_one_sequence():
    book = Ledger()
    book.model_start()
    book.approval("charge", {"amount": 1}, True)
    entry = book.enter("charge", {"amount": 1})
    book.cancel()
    assert (book.models[0].seq, book.approvals[0].seq, entry.seq, book.cancels[0]) == (1, 2, 3, 4)
    assert entry.args == book.approvals[0].args and entry.outcome not in (RETURNED, RAISED)


def test_the_digest_is_exact_and_the_loose_one_joins_two_spellings_of_a_number():
    assert digest({"a": 1, "b": 2}) == digest({"b": 2, "a": 1})
    assert digest({"a": 5}) != digest({"a": 5.0})
    assert loose_digest({"a": 5}) == loose_digest({"a": 5.0})
    assert loose_digest({"a": 5}) != loose_digest({"a": 5.5})
    assert loose_digest({"a": True}) != loose_digest({"a": 1})
