"""Text to plan: strict JSON, a closed schema, a deterministic order and a stable fingerprint."""
import json

import pytest

from helpers import make_registry
from hermes_agent import Limits, PlanError
from hermes_agent.plan import build_plan, parse_document
from hermes_agent.testing import plan_json, step_fixed, step_reason, step_tool
from secbase.profile import DEFAULT

REGISTRY = make_registry([])
TOOLS = {name: REGISTRY.get(name) for name in REGISTRY.names}


def build(document, limits=Limits(), usable=None, gated=frozenset({"save_note"})):
    if isinstance(document, str):
        document = parse_document(document, limits.max_plan_chars)
    return build_plan(document, tools=TOOLS, usable=frozenset(TOOLS) if usable is None else usable, gated=gated, limits=limits,
                      profile=DEFAULT)


def code_of(document, **kwargs) -> str:
    with pytest.raises(PlanError) as caught:
        build(document, **kwargs)
    return caught.value.code


def doc(*steps, **over) -> dict:
    return {**json.loads(plan_json(*steps)), **over}


def test_a_valid_plan_keeps_what_was_declared():
    plan = build(plan_json(step_tool("sum", "add", "echo", max_calls=2), step_fixed("save", "save_note", after=("sum",), text="x"),
                           step_reason("end", after=("save",)), goal="add then save"))
    assert plan.goal == "add then save"
    assert [(s.number, s.id, s.kind, s.depends_on) for s in plan.steps] == [
        (1, "sum", "tool", ()), (2, "save", "fixed_call", ("sum",)), (3, "end", "reason", ("save",))]
    assert plan.steps[0].tools == ("add", "echo") and plan.steps[0].max_calls == 2
    assert plan.steps[1].call_name == "save_note" and plan.steps[1].arguments() == {"text": "x"}
    assert len(plan.hash) == 64


def test_the_order_puts_dependencies_first_and_breaks_ties_by_declaration():
    plan = build(plan_json(step_reason("c", after=("a",)), step_reason("b"), step_reason("a"), step_reason("d")))
    assert [s.id for s in plan.order] == ["b", "a", "c", "d"]


def test_the_fingerprint_ignores_layout_and_key_order_but_not_content():
    one = plan_json(step_reason("a"), step_reason("b"), step_fixed("s", "save_note", after=("a", "b"), text="x"))
    shuffled = json.loads(one)
    shuffled["steps"][2]["depends_on"] = ["b", "a"]
    again = json.dumps(shuffled, indent=4, sort_keys=True)
    assert build(one).hash == build(again).hash
    assert build(one).hash != build(one.replace('"x"', '"y"')).hash


def test_the_arguments_of_a_fixed_call_are_a_fresh_copy_each_time():
    step = build(plan_json(step_fixed("s", "save_note", text="x"))).steps[0]
    step.arguments()["text"] = "changed"
    assert step.arguments() == {"text": "x"}


@pytest.mark.parametrize("text, code", [
    ("", "not_json"),
    ("here is the plan", "not_json"),
    ("```json\n" + plan_json(step_reason("a")) + "\n```", "not_json"),
    (plan_json(step_reason("a")) + " and that is it", "not_json"),
    (plan_json(step_reason("a")) + plan_json(step_reason("b")), "not_json"),
    ('{"version": NaN}', "not_json"),
    ('{"version": Infinity}', "not_json"),
    ('{"version": 1e999}', "not_json"),
    ('{"version": 1, "version": 1}', "duplicate_key"),
    ('{"a": {"b": 1, "b": 2}}', "duplicate_key"),
    ('{"a":' * 40 + "1" + "}" * 40, "too_deep"),
    ("[" * 5000, "too_deep"),
    ('"' + "x" * 9000 + '"', "too_large"),
])
def test_text_that_is_not_exactly_one_acceptable_json_value_is_refused(text, code):
    with pytest.raises(PlanError) as caught:
        parse_document(text, 8000)
    assert caught.value.code == code


def test_brackets_inside_a_string_do_not_count_as_depth():
    assert parse_document(json.dumps({"a": '{{{{{{{{{{[[[[[[ "quoted" \\ {'}), 8000)["a"].startswith("{{")


def test_not_a_string_is_not_a_plan():
    with pytest.raises(PlanError):
        parse_document(None, 8000)


GOOD = step_reason("a")


@pytest.mark.parametrize("document, code", [
    ([], "bad_shape"),
    ("x", "not_json"),
    (doc(GOOD, extra=1), "unknown_key"),
    ({"version": 1, "steps": [GOOD]}, "bad_shape"),
    (doc(GOOD, version=2), "bad_shape"),
    (doc(GOOD, version=True), "bad_shape"),
    (doc(GOOD, version=1.0), "bad_shape"),
    (doc(GOOD, goal=""), "bad_shape"),
    (doc(GOOD, goal=7), "bad_type"),
    (doc(GOOD, goal="g" * 301), "too_large"),
    (doc(GOOD, steps={}), "bad_type"),
    (doc(), "empty_plan"),
    (doc(*[step_reason(f"s{i}") for i in range(9)]), "too_many_steps"),
    (doc("a"), "bad_type"),
    (doc({**GOOD, "kind": "shell"}), "bad_shape"),
    (doc({**GOOD, "kind": ["reason"]}), "bad_shape"),
    (doc({**GOOD, "note": "x"}), "unknown_key"),
    (doc({**GOOD, "tools": ["echo"]}), "unknown_key"),                  # a reason step has no tools
    (doc({**GOOD, "max_calls": 3}), "unknown_key"),
    (doc({**step_tool("a", "echo"), "call": {}}), "unknown_key"),
    (doc({"id": "a", "kind": "reason"}), "bad_shape"),
    (doc({**GOOD, "id": "A"}), "bad_id"),
    (doc({**GOOD, "id": "a b"}), "bad_id"),
    (doc({**GOOD, "id": "a" * 21}), "bad_id"),
    (doc({**GOOD, "id": 1}), "bad_id"),
    (doc({**GOOD, "title": "t" * 121}), "too_large"),
    (doc(GOOD, GOOD), "duplicate_id"),
    (doc(step_reason("a", after=("a",))), "self_dependency"),
    (doc(step_reason("a", after=("z",))), "unknown_dependency"),
    (doc(step_reason("a", after=("b",)), step_reason("b", after=("a",))), "cycle"),
    (doc(step_reason("a", after=("c",)), step_reason("b", after=("a",)), step_reason("c", after=("b",))), "cycle"),
    (doc({**GOOD, "depends_on": "a"}), "bad_type"),
    (doc({**GOOD, "depends_on": [1]}), "bad_type"),
    (doc(step_reason("a"), step_reason("b", after=("a", "a"))), "bad_shape"),
    (doc(step_reason("x", after=("a", "b", "c", "d", "e"))), "too_many_deps"),
    (doc({"id": "a", "title": "t", "kind": "tool"}), "bad_shape"),
    (doc(step_tool("a")), "bad_shape"),
    (doc(step_tool("a", "echo", "add", "slow", "big")), "bad_shape"),
    (doc(step_tool("a", "echo", "echo")), "bad_shape"),
    (doc({**step_tool("a", "echo"), "tools": "echo"}), "bad_type"),
    (doc(step_tool("a", "shell")), "unknown_tool"),
    (doc(step_tool("a", "Echo")), "unknown_tool"),
    (doc(step_tool("a", "save_note")), "needs_fixed_call"),
    (doc({**step_tool("a", "echo"), "max_calls": 0}), "bad_budget"),
    (doc(step_tool("a", "echo", max_calls=-1)), "bad_budget"),
    (doc(step_tool("a", "echo", max_calls=True)), "bad_budget"),
    (doc(step_tool("a", "echo", max_calls=2.0)), "bad_budget"),
    (doc(step_tool("a", "echo", max_calls="5")), "bad_budget"),
    (doc({"id": "a", "title": "t", "kind": "fixed_call"}), "bad_call"),
    (doc({"id": "a", "title": "t", "kind": "fixed_call", "call": {"name": "echo"}}), "bad_call"),
    (doc({"id": "a", "title": "t", "kind": "fixed_call", "call": {"name": "echo", "arguments": {}, "as": "root"}}), "bad_call"),
    (doc({"id": "a", "title": "t", "kind": "fixed_call", "call": {"name": ["echo"], "arguments": {}}}), "bad_call"),
    (doc({"id": "a", "title": "t", "kind": "fixed_call", "call": {"name": "echo", "arguments": []}}), "bad_call"),
    (doc(step_fixed("a", "shell", text="x")), "unknown_tool"),
    (doc(step_fixed("a", "echo")), "bad_call"),                          # a required argument is missing
    (doc(step_fixed("a", "echo", text="x", path="/etc")), "bad_call"),    # an argument the tool does not have
    (doc(step_fixed("a", "echo", text={"nested": 1})), "bad_call"),
    (doc(step_fixed("a", "echo", text=["x"])), "bad_call"),
    (doc(step_fixed("a", "echo", text=None)), "bad_call"),
    (doc(step_fixed("a", "echo", text="x" * 4001)), "bad_call"),
])
def test_a_plan_outside_the_schema_is_refused_with_its_code(document, code):
    if isinstance(document, str):
        with pytest.raises(PlanError) as caught:
            build(document)
        assert caught.value.code == code
    else:
        assert code_of(document) == code


def test_a_tool_this_caller_may_not_use_is_refused_in_both_forms():
    readers = frozenset({"echo", "add"})
    assert code_of(doc(step_tool("a", "slow")), usable=readers) == "tool_not_authorised"
    assert code_of(doc(step_fixed("a", "save_note", text="x")), usable=readers) == "tool_not_authorised"


def test_a_declared_budget_is_clamped_and_never_raised():
    assert build(doc(step_tool("a", "echo", max_calls=10 ** 9))).steps[0].max_calls == Limits().max_step_calls
    assert build(doc(step_tool("a", "echo"))).steps[0].max_calls == Limits().max_step_calls
    assert build(doc(step_tool("a", "echo", max_calls=1))).steps[0].max_calls == 1
    assert build(doc(step_tool("a", "echo", max_calls=9)), limits=Limits(max_step_calls=2)).steps[0].max_calls == 2


@pytest.mark.parametrize("junk", [None, 0, True, 1.5, "", [], {}, [[]], {"version": {}}, {"version": 1, "goal": [], "steps": 1},
                                  {"version": 1, "goal": "g", "steps": [None]}, {"version": 1, "goal": "g", "steps": [{"kind": {}}]},
                                  {"version": 1, "goal": "g", "steps": [{"kind": "tool", "id": [], "title": {}, "tools": [{}]}]},
                                  {"version": 1, "goal": "g", "steps": [{"kind": "reason", "id": "a", "title": "t", "depends_on": [{}]}]}])
def test_junk_is_refused_and_never_crashes_the_validator(junk):
    with pytest.raises(PlanError):
        build(junk)
