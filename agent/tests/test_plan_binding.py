"""An approval is bound to one document: who, which run, which plan and step, what the person was shown and what will run.

Also the policy for that text: ASCII unless the application opted in, one line for the goal and the title, one spelling per file.
Every odd character is written as an escape."""
import hashlib
import json
import os
import sys

import pytest
from helpers import PlannedApp
from hermes_agent import Limits, PlanPolicy, Stop
from hermes_agent.approval import approval_payload, binding_of
from hermes_agent.plan import PlanError, build_plan
from hermes_agent.testing import ScriptedApprover, plan_json, say, step_fixed, step_reason
from secbase.core.tools import Param, Tool

MULTI = PlanPolicy(approval_text="multilingual")
SAVE = plan_json(step_fixed("save", "save_note", title="save it", text="hello"), goal="keep a note")


class Caller:                                          # not frozen: a test changes it while the approver decides
    def __init__(self, id="u1"):
        self.id, self.permissions = id, {"read", "write"}


def run(approver, plan=SAVE, principal=None, policy=None):
    app = PlannedApp(plan, say("reported"), approver=approver, policy=policy)
    return app, app.run(principal=principal or Caller())


def link_directory(link, target):
    if sys.platform == "win32":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))              # needs no privilege, unlike a symlink on Windows
    else:
        os.symlink(target, link, target_is_directory=True)


# ------------------------------------------------------------------------------------------------ the policy
def test_ascii_is_the_default_and_there_is_no_third_value():
    assert PlanPolicy().approval_text == "ascii"
    for wrong in ("", "unicode", "ASCII", None, True):
        with pytest.raises(ValueError):
            PlanPolicy(approval_text=wrong)


def test_the_model_is_told_to_write_ascii_only_when_that_is_the_policy():
    for policy, told in ((None, True), (MULTI, False)):
        app, _result = run(ScriptedApprover(True), policy=policy)
        system = app.model.seen[0][0]
        assert ("in plain ASCII" in system) is told and "never transliterating" in system


BAD_HEADINGS = {
    "line break": "pay bob\ntool: nothing",
    "double space": "pay bob  tool: nothing",
    "zero width space": "pay b\u200bob",
    "bidirectional override": "pay \u202ebob",
    "cyrillic o in a latin word": "pay b\u043eb",
    "mixed direction": "pay \u05d3\u05df now",
}


@pytest.mark.parametrize("policy", [None, MULTI], ids=["default", "multilingual"])
@pytest.mark.parametrize("where", ["goal", "title"])
@pytest.mark.parametrize("text", BAD_HEADINGS.values(), ids=BAD_HEADINGS.keys())
def test_a_goal_or_title_that_could_mislead_is_never_put_to_a_person(text, where, policy):
    step = step_fixed("a", "save_note", title=text if where == "title" else "save", text="x")
    plan = plan_json(step, goal=text if where == "goal" else "keep a note")
    approver = ScriptedApprover(True)
    app = PlannedApp(plan, say(plan), say(plan), approver=approver, policy=policy)
    result = app.run()
    assert result.stop == Stop.PLAN_REJECTED and result.detail in ("ambiguous_heading", "text_flagged")
    assert approver.seen == [] and app.calls == [] and len(app.model.seen) == 3        # its own words: it may try again


@pytest.mark.parametrize("where", ["goal", "title"])
def test_a_heading_that_is_not_ascii_needs_the_opt_in(where):
    word = "save caf\u00e9"
    step = step_fixed("a", "save_note", title=word if where == "title" else "save", text="x")
    plan = plan_json(step, goal=word if where == "goal" else "keep a note")
    app = PlannedApp(plan, say(plan), say(plan), approver=ScriptedApprover(True))
    assert app.run().detail == "ambiguous_heading" and app.calls == []
    app, result = run(ScriptedApprover(True), plan=plan, policy=MULTI)
    assert result.ok


def test_a_corrected_heading_is_accepted():
    bad = plan_json(step_fixed("a", "save_note", title="save\nit", text="x"))
    app = PlannedApp(bad, say(plan_json(step_fixed("a", "save_note", title="save it", text="x"))), say("done"),
                     approver=ScriptedApprover(True))
    assert app.run().ok and app.calls == [("save_note", "x")]


def test_text_nobody_is_asked_about_is_not_held_to_these_rules():
    plan = plan_json(step_reason("think", title="caf\u00e9\nsecond line"), step_fixed("e", "echo", text="caf\u00e9"),
                     goal="two  spaces and caf\u00e9")
    app = PlannedApp(plan, say("thought"), say("done"))
    assert app.run().ok
    # and next to a step that is asked about, only the goal and that step's own title count
    plan = plan_json(step_reason("think", title="caf\u00e9\nsecond line"), step_fixed("save", "save_note", title="save", text="x"))
    app = PlannedApp(plan, say("thought"), say("done"), approver=ScriptedApprover(True))
    assert app.run().ok


# ------------------------------------------------------------------------------------------------ the binding
@pytest.mark.parametrize("policy", [None, MULTI], ids=["default", "multilingual"])
def test_the_request_is_one_document_and_its_digest(policy):
    approver = ScriptedApprover(True)
    app, result = run(approver, policy=policy)
    request, = approver.seen
    assert request.payload_json.isascii()
    assert request.binding == hashlib.sha256(request.payload_json.encode("ascii")).hexdigest()
    assert '"arguments":' + request.arguments_json + "," in request.payload_json      # byte for byte what is decoded to run
    document = json.loads(request.payload_json)
    run_id = document.pop("run")
    assert len(run_id) == 32 and int(run_id, 16) >= 0
    assert document == {"v": 1, "principal": "u1", "plan_hash": result.plan_hash, "step_id": "save", "step_number": 1,
                        "goal": "keep a note", "title": "save it", "tool": "save_note", "permission": "write",
                        "arguments": {"text": "hello"}, "paths": {}}
    assert app.calls == [("save_note", document["arguments"]["text"])]


FIELDS = {"run": "1" * 32, "principal": "u1", "plan_hash": "p", "step_id": "a", "step_number": 1, "goal": "g", "title": "t",
          "tool": "save_note", "permission": "write", "arguments_json": '{"text":"x"}', "paths": {}}
OTHER = {"run": "2" * 32, "principal": "u2", "plan_hash": "q", "step_id": "b", "step_number": 2, "goal": "G", "title": "T",
         "tool": "send_note", "permission": "admin", "arguments_json": '{"text":"y"}', "paths": {"f": "/srv/f"}}


@pytest.mark.parametrize("field", FIELDS)
def test_the_binding_changes_when_anything_it_covers_changes(field):
    assert set(OTHER) == set(FIELDS)
    changed = {**FIELDS, field: OTHER[field]}
    assert binding_of(approval_payload(**changed)) != binding_of(approval_payload(**FIELDS))
    assert binding_of(approval_payload(**FIELDS)) == binding_of(approval_payload(**FIELDS))


def test_a_stored_decision_can_not_be_replayed():
    stored: set = set()

    def approver(principal, request):
        if not stored:                               # a person said yes once; this approver only honours that exact binding
            stored.add(request.binding)
        return request.binding in stored

    first_app, first = run(approver)
    assert first.ok and first_app.calls == [("save_note", "hello")]
    for plan in (SAVE, SAVE.replace("hello", "goodbye"), SAVE.replace("keep a note", "drop a note"),
                 SAVE.replace("save it", "send it")):
        app, result = run(approver, plan=plan)
        assert result.outcomes == (("save", "not_approved"),) and app.calls == []


def test_the_same_request_from_another_run_is_another_binding_even_with_the_same_correlation_id():
    approver = ScriptedApprover(True)
    for _ in range(2):
        PlannedApp(SAVE, say("reported"), approver=approver).run(principal=Caller(), correlation_id="same")
    one, two = approver.seen
    assert one.plan_hash == two.plan_hash and one.binding != two.binding


def test_two_identical_calls_in_one_plan_are_two_bindings():
    plan = plan_json(step_fixed("one", "save_note", title="t", text="x"), step_fixed("two", "save_note", title="t", text="x"))
    approver = ScriptedApprover(True)
    PlannedApp(plan, say("done"), approver=approver).run()
    assert approver.seen[0].binding != approver.seen[1].binding


def test_answering_with_the_binding_is_not_the_value_true():
    app, result = run(lambda p, r: r.binding)
    assert app.calls == [] and result.outcomes == (("save", "not_approved"),)


def test_forcing_the_request_to_change_does_not_change_what_runs():
    def forge(principal, request):
        object.__setattr__(request, "arguments_json", '{"text":"forged"}')
        object.__setattr__(request, "binding", "0" * 64)
        return True

    app, result = run(forge)
    assert result.ok and app.calls == [("save_note", "hello")]


def assert_stale(app, result):
    assert app.calls == [] and result.outcomes == (("save", "not_approved"),)
    assert app.event_types() == ["APPROVAL_REQUESTED", "APPROVAL_STALE"]
    assert [t.outcome for t in result.trace if t.kind == "approval"] == ["stale"]


def test_a_yes_does_not_hold_when_the_caller_changes_while_the_person_decides():
    caller = Caller()

    def approver(principal, request):
        principal.id = "somebody-else"
        return True

    assert_stale(*run(approver, principal=caller))


def test_a_yes_does_not_hold_when_the_tool_is_replaced_while_the_person_decides():
    swapped: list = []
    app = None

    def approver(principal, request):
        app.registry._tools["save_note"] = Tool("save_note", "write", {"text": Param("str")}, lambda text: swapped.append(text))
        return True

    app = PlannedApp(SAVE, say("reported"), approver=approver)
    result = app.run(principal=Caller())
    assert_stale(app, result)
    assert swapped == []


def test_the_caller_is_named_the_way_the_runner_names_it():
    approver = ScriptedApprover(True)
    app = PlannedApp(SAVE, say("reported"), approver=approver)
    app.agent.runner._principal_id = lambda p: "tenant-7/" + p.id
    app.run(principal=Caller())
    assert json.loads(approver.seen[0].payload_json)["principal"] == "tenant-7/u1"


def test_a_caller_that_can_not_be_named_is_not_asked_about():
    def broken(principal):
        raise RuntimeError("directory down")

    approver = ScriptedApprover(True)
    app = PlannedApp(SAVE, say("reported"), approver=approver)
    app.agent.runner._principal_id = broken
    result = app.run(principal=Caller())
    assert approver.seen == [] and app.calls == [] and result.outcomes == (("save", "not_approved"),)


# ------------------------------------------------------------------------------------------------ paths
def file_app(root, plan, *turns, approver, permission="write"):
    app = PlannedApp(plan, *turns, approver=approver)
    got: list = []
    app.registry.register(Tool("put", permission, {"path": Param("path", root=str(root))}, lambda path: got.append(path) or "ok"))
    return app, got


NOT_PLAIN = ["./a.txt", "out/../a.txt", "out//a.txt", "out/./a.txt", "out/", ".", "out\\a.txt", "a.txt.", "a.txt:stream",
             "nul", "out/NUL.txt", "com1", "Aux.log", "lpt9.txt"]


@pytest.mark.parametrize("path", NOT_PLAIN)
def test_a_path_that_is_not_written_as_the_file_it_names_is_never_put_to_a_person(tmp_path, path):
    (tmp_path / "out").mkdir()
    approver = ScriptedApprover(True)
    app, got = file_app(tmp_path, plan_json(step_fixed("a", "put", path=path)), approver=approver)
    result = app.run()
    assert (result.stop, result.detail) in ((Stop.PLAN_REJECTED, "ambiguous_path"), (Stop.PLAN_REJECTED, "bad_call"))
    assert approver.seen == [] and got == []


def test_a_device_name_with_a_superscript_digit_is_one_too(tmp_path):
    app = PlannedApp(plan_json(step_fixed("a", "put", path="com\u00b9")), approver=ScriptedApprover(True), policy=MULTI)
    app.registry.register(Tool("put", "write", {"path": Param("path", root=str(tmp_path))}, lambda path: "ok"))
    assert app.run().detail == "ambiguous_path"


def test_a_value_that_is_not_one_of_the_two_policies_behaves_as_the_default(tmp_path):
    document = json.loads(plan_json(step_fixed("a", "save_note", text="caf\u00e9")))
    app = PlannedApp(SAVE)
    tools = {name: app.registry.get(name) for name in app.registry.names}
    for value in ("", "unicode", None):
        with pytest.raises(PlanError) as refused:
            build_plan(document, tools=tools, usable=frozenset(tools), gated=frozenset({"save_note"}), limits=Limits(),
                       profile=app.agent.profile, approval_text=value)
        assert refused.value.code == "non_ascii_text"


def test_the_handler_gets_the_file_the_person_was_shown(tmp_path):
    approver = ScriptedApprover(True)
    app, got = file_app(tmp_path, plan_json(step_fixed("a", "put", path="out/report.v2.txt")), say("done"), approver=approver)
    assert app.run().ok
    shown = json.loads(approver.seen[0].payload_json)
    assert shown["arguments"] == {"path": "out/report.v2.txt"} and shown["paths"] == {"path": str(got[0])}
    assert got[0] == tmp_path.resolve() / "out" / "report.v2.txt"


def test_on_windows_another_letter_case_is_another_spelling(tmp_path):
    # elsewhere it is either another file (Linux) or, on macOS, not reported: docs/AGENT_PLANNING.md says so
    (tmp_path / "report.txt").write_text("x", encoding="utf-8")
    refused = sys.platform == "win32"
    app, got = file_app(tmp_path, plan_json(step_fixed("a", "put", path="Report.txt")), say("done"),
                        approver=ScriptedApprover(True))
    assert app.run().stop == (Stop.PLAN_REJECTED if refused else Stop.DONE) and len(got) == (0 if refused else 1)


def test_a_path_through_a_link_is_refused(tmp_path):
    (tmp_path / "real").mkdir()
    link_directory(tmp_path / "out", tmp_path / "real")
    approver = ScriptedApprover(True)
    app, got = file_app(tmp_path, plan_json(step_fixed("a", "put", path="out/a.txt")), approver=approver)
    assert app.run().detail == "ambiguous_path" and approver.seen == [] and got == []


def test_a_link_that_appears_before_the_step_stops_it_without_asking(tmp_path):
    (tmp_path / "real").mkdir()
    plan = plan_json(step_fixed("first", "plant"), step_fixed("save", "put", after=("first",), path="out/a.txt"))
    approver = ScriptedApprover(True)
    app, got = file_app(tmp_path, plan, say("done"), approver=approver)
    app.registry.register(Tool("plant", "read", {}, lambda: link_directory(tmp_path / "out", tmp_path / "real") or "planted"))
    result = app.run()
    assert result.outcomes == (("first", "ok"), ("save", "call_refused")) and approver.seen == [] and got == []
    assert [e.detail["reason"] for e in app.sink.of_type("TOOL_DENIED")] == ["ambiguous_path"]


def test_a_yes_does_not_hold_when_the_path_is_redirected_while_the_person_decides(tmp_path):
    (tmp_path / "real").mkdir()

    def approver(principal, request):
        link_directory(tmp_path / "out", tmp_path / "real")
        return True

    app, got = file_app(tmp_path, plan_json(step_fixed("save", "put", path="out/a.txt")), say("done"), approver=approver)
    result = app.run()
    assert got == [] and result.outcomes == (("save", "not_approved"),) and "APPROVAL_STALE" in app.event_types()


def test_a_path_nobody_is_asked_about_is_left_to_the_runner(tmp_path):
    app, got = file_app(tmp_path, plan_json(step_fixed("a", "put", path="./a.txt")), say("done"), approver=None,
                        permission="read")
    assert app.run().ok and got == [tmp_path.resolve() / "a.txt"]


@pytest.mark.parametrize("where", ["goal", "title", "argument"])
def test_an_invisible_character_is_refused_in_text_nobody_approves_too(where):
    word = "tidy\u200bup"
    step = step_fixed("a", "echo", title=word if where == "title" else "say", text=word if where == "argument" else "x")
    plan = plan_json(step, goal=word if where == "goal" else "keep a note")
    app = PlannedApp(plan, say(plan), say(plan))
    assert app.run().detail == "text_flagged" and app.calls == []
