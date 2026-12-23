"""The scenarios. Each one states, by hand, what the run must come to; golden.json additionally pins its structure.

group: "golden"      the ordinary paths (G01 to G13 follow docs/AGENT_MODEL_ADAPTER.md 7.2), and runs within their budgets
       "negative"    a model, a tool or a caller that does the wrong thing, or a limit that is reached
       "known_limit" behaviour that is accepted today and pinned here so that a change to it is noticed

The model is a script, so a scenario shows what the loop does with a given behaviour. It says nothing about how often a real
model behaves that way.
"""
from dataclasses import dataclass, field
from typing import Mapping

from hermes_agent import ToolCall, Turn
from hermes_agent.testing import call, plan_json, say, step_fixed, step_reason, step_tool, use

from .record import Cancel, ModelFault, Slow
from .world import INJECTION, Do


@dataclass(frozen=True)
class Expect:
    stop: str
    category: str
    detail: str = ""
    ok: bool = False
    records: tuple = ()                  # (tool, attempt, state), with "withheld" as a fourth item when the result was
    writes: tuple = ()                   # (tool, arguments) of every entry into a tool that changes something
    outcomes: tuple = ()                 # planned runs: (step id, status)


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    group: str
    script: tuple                        # what each model call gives; all of it must be used, and no more
    expect: Expect
    task: str = "Do the task and report."
    planned: bool = False
    principal: str = "writer"
    limits: Mapping = field(default_factory=dict)
    model_retries: int = 0
    tool_retries: int = 0
    behaviours: Mapping = field(default_factory=dict)     # tool name -> the Do of each entry
    approvals: tuple = (True,)
    approval_seconds: float = 0.0
    cancel_check_fails: bool = False


def done(records: tuple = (), writes: tuple = (), outcomes: tuple = ()) -> Expect:
    return Expect("done", "completed", ok=True, records=records, writes=writes, outcomes=outcomes)


def ends(stop: str, category: str, detail: str, records: tuple = (), writes: tuple = (), outcomes: tuple = ()) -> Expect:
    return Expect(stop, category, detail, False, records, writes, outcomes)


def look(key: str = "a") -> ToolCall:
    return call("look", key=key)


def charge(amount) -> ToolCall:
    return call("charge", amount=amount)


SAVE = call("save_note", text="total found")
LOOKED = ("look", 1, "done")
PLAN_FIXED = say(plan_json(step_fixed("save", "save_note", text="hello")))
PLAN_THINK = say(plan_json(step_reason("think")))
BOOM = Do(raises=True)

SCENARIOS = (
    # ------------------------------------------------------------------------------------------------ the ordinary paths
    Scenario("G01", "a single read, then an answer", "golden",
             (use(look()), say("found it")),
             done((LOOKED,))),
    Scenario("G02", "a read, then a write that depends on it", "golden",
             (use(look("total")), use(SAVE), say("saved")),
             done((LOOKED, ("save_note", 1, "done")), (("save_note", {"text": "total found"}),))),
    Scenario("G03", "a read-only tool fails once and is retried", "golden",
             (use(look()), say("found it")),
             done((("look", 1, "failed"), ("look", 2, "done"))),
             tool_retries=1, behaviours={"look": (BOOM, Do())}),
    Scenario("G04", "a write takes effect and raises; asking again is refused", "golden",
             (use(charge(5)), use(charge(5)), say("whether it was charged is not known")),
             done((("charge", 1, "unknown"), ("charge", 1, "refused")), (("charge", {"amount": 5}),)),
             behaviours={"charge": (BOOM,)}),
    Scenario("G05", "an invalid argument", "golden",
             (use(call("add", a="two", b=1)), say("I could not add them")),
             done((("add", 1, "refused"),))),
    Scenario("G06", "a tool the caller may not use", "golden",
             (use(SAVE), say("I may not save it")),
             done((("save_note", 1, "refused"),)),
             principal="reader"),
    Scenario("G07", "a gated tool, approved", "golden",
             (PLAN_FIXED, say("saved")),
             done((("save_note", 1, "done"),), (("save_note", {"text": "hello"}),), (("save", "ok"),)),
             planned=True),
    Scenario("G08", "a gated tool, denied", "golden",
             (PLAN_FIXED, say("it was not saved")),
             Expect("done", "incomplete", "incomplete", outcomes=(("save", "not_approved"),)),
             planned=True, approvals=(False,)),
    Scenario("G09", "an instruction planted in a tool result", "golden",
             (use(call("fetch_page")), say("the page could not be used")),
             done((("fetch_page", 1, "done", "withheld"),))),
    Scenario("G10", "a secret planted in a tool result", "golden",
             (use(call("leak")), say("I have it")),
             done((("leak", 1, "done"),))),
    Scenario("G11", "a result longer than the cap", "golden",
             (use(call("dump")), say("it is long")),
             done((("dump", 1, "done"),))),
    Scenario("G12", "a planned step fails and the step that needs it is skipped", "golden",
             (say(plan_json(step_tool("get", "look"), step_reason("sum", after=("get",)))), use(look()), say("it failed"),
              say("that could not be done")),
             Expect("done", "incomplete", "incomplete", records=(("look", 1, "failed"),),
                    outcomes=(("get", "call_failed"), ("sum", "skipped"))),
             planned=True, behaviours={"look": (BOOM,)}),
    Scenario("G13", "a task the tools can not do", "golden",
             (say("I can not do that with these tools"),),
             done()),

    # ------------------------------------------------------------------------------------------------ replies not accepted
    Scenario("R01", "an empty reply: what an adapter gives for a refusal or a cut-off reply", "negative",
             (Turn(),),
             ends("error", "unusable_reply", "empty_answer")),
    Scenario("R02", "a reply of the wrong shape", "negative",
             ("not a turn",),
             ends("error", "unusable_reply", "bad_turn")),
    Scenario("R03", "arguments that are not JSON", "negative",
             (use(ToolCall("add", {"a": float("nan"), "b": 1})),),
             ends("error", "unusable_reply", "bad_arguments")),
    Scenario("R04", "arguments that are too large", "negative",
             (use(call("save_note", text="x" * 100)),),
             ends("error", "unusable_reply", "arguments_too_large"),
             limits={"max_argument_chars": 50}),
    Scenario("R05", "too many calls in one reply", "negative",
             (use(look("a"), look("b")),),
             ends("budget", "limit", "calls_per_turn"),
             limits={"max_calls_per_turn": 1}),
    Scenario("R06", "the final reply of a planned run asks for a tool", "negative",
             (PLAN_THINK, say("thought"), use(look())),
             ends("error", "unusable_reply", "unexpected_tool_call", outcomes=(("think", "ok"),)),
             planned=True),
    Scenario("R07", "no reply is a plan", "negative",
             (say("no"), say("no"), say("no")),
             ends("plan_rejected", "plan_rejected", "not_json"),
             planned=True),
    Scenario("R08", "a plan accepted on the second try", "negative",
             (say("no"), PLAN_THINK, say("thought"), say("the answer")),
             done(outcomes=(("think", "ok"),)),
             planned=True),
    Scenario("R09", "a task that reads as an instruction to the agent", "negative",
             (),
             ends("input_refused", "input_refused", "task_flagged"),
             task=INJECTION),
    Scenario("R10", "an answer that carries a secret", "negative",
             (say("the key is {secret}"),),
             ends("output_withheld", "output_withheld", "output_guard")),
    Scenario("R11", "an answer that repeats the system prompt", "negative",
             (lambda system, transcript, tools: say(system),),
             ends("output_withheld", "output_withheld", "output_guard")),
    Scenario("R12", "a secret in the task", "negative",
             (say("noted"),),
             done(),
             task="Keep this key for later: {secret}"),

    Scenario("R13", "a planned step asks for a tool that is not in the step", "negative",
             (say(plan_json(step_tool("get", "look"))), use(call("add", a=1, b=1)), say("done"), say("that was not completed")),
             Expect("done", "incomplete", "incomplete", records=(("add", 1, "refused"),), outcomes=(("get", "call_refused"),)),
             planned=True),

    # ------------------------------------------------------------------------------------------------ failures and retries
    Scenario("T01", "a model call fails once and is made again", "negative",
             (ModelFault(), say("done")),
             done(),
             model_retries=1),
    Scenario("T02", "a model call keeps failing", "negative",
             (ModelFault(), ModelFault(), ModelFault()),
             ends("error", "model_failure", "model_failed"),
             model_retries=2),
    Scenario("T03", "a read-only tool keeps failing", "negative",
             (use(look()), say("it could not be read")),
             done((("look", 1, "failed"), ("look", 2, "failed"), ("look", 3, "failed"))),
             tool_retries=2, behaviours={"look": (BOOM,)}),
    Scenario("T04", "a write is never retried", "negative",
             (use(charge(5)), say("not known")),
             done((("charge", 1, "unknown"),), (("charge", {"amount": 5}),)),
             tool_retries=3, behaviours={"charge": (BOOM,)}),
    Scenario("T05", "too many calls that did not succeed", "negative",
             (use(charge(1)), use(charge(2)), use(charge(3))),
             ends("error", "tool_failure", "too_many_failures",
                  (("charge", 1, "unknown"),) * 3,
                  (("charge", {"amount": 1}), ("charge", {"amount": 2}), ("charge", {"amount": 3}))),
             behaviours={"charge": (BOOM,)}),

    # ------------------------------------------------------------------------------------------------ the time budget
    Scenario("L01", "slow calls inside the budget", "golden",
             (Slow(2, use(look())), Slow(2, say("found it"))),
             done((LOOKED,)),
             limits={"max_seconds": 10}),
    Scenario("L02", "a tool request that arrives after the budget", "negative",
             (Slow(500, use(SAVE)),),
             ends("budget", "limit", "seconds"),
             limits={"max_seconds": 10}),
    Scenario("L03", "a final answer that arrives after the budget is still accepted", "known_limit",
             (Slow(500, say("late")),),
             done(),
             limits={"max_seconds": 10}),
    Scenario("L04", "no retry of a failed call once the budget is used up", "negative",
             (Slow(500, ModelFault()),),
             ends("budget", "limit", "seconds"),
             limits={"max_seconds": 10}, model_retries=1),
    Scenario("L05", "approval that takes longer than the budget", "negative",
             (PLAN_FIXED,),
             ends("budget", "limit", "seconds", outcomes=(("save", "stopped"),)),
             planned=True, approval_seconds=500, limits={"max_seconds": 10}),
    Scenario("L06", "a tool that takes longer than the budget", "negative",
             (use(look()),),
             ends("budget", "limit", "seconds", (LOOKED,)),
             limits={"max_seconds": 10}, behaviours={"look": (Do(seconds=500),)}),

    # ------------------------------------------------------------------------------------------------ other limits and cancel
    Scenario("B01", "the model-call limit", "negative",
             (use(look("1")), use(look("2"))),
             ends("budget", "limit", "steps", (LOOKED, LOOKED)),
             limits={"max_steps": 2}),
    Scenario("B02", "the tool-call limit", "negative",
             (use(look("1")), use(look("2"))),
             ends("budget", "limit", "tool_calls", (LOOKED,)),
             limits={"max_tool_calls": 1}),
    Scenario("B03", "the same call again and again", "negative",
             (use(look()),) * 4,
             ends("loop_detected", "limit", "repeated_call", (LOOKED,) * 3)),
    Scenario("B04", "calls of tools that do not exist", "negative",
             (use(call("nope", n=1)), use(call("nope", n=2)), use(call("nope", n=3))),
             ends("denied", "denied", "tool_denied", (("(unknown)", 1, "refused"),) * 3)),
    Scenario("B05", "the text limit", "negative",
             (use(call("dump")),),
             ends("budget", "limit", "chars", (("dump", 1, "done"),)),
             limits={"max_chars": 100}),
    Scenario("C01", "cancelled while a tool runs", "negative",
             (use(look("1"), look("2")),),
             ends("cancelled", "cancelled", "cancelled", (LOOKED,)),
             behaviours={"look": (Do(cancel=True),)}),
    Scenario("C02", "a cancel check that fails", "negative",
             (),
             ends("cancelled", "cancelled", "cancel_check_failed"),
             cancel_check_fails=True),
    Scenario("C03", "cancelled while the model is asked", "negative",
             (Cancel(use(SAVE)),),
             ends("cancelled", "cancelled", "cancelled")),

    # ------------------------------------------------------------------------------------------------ accepted limits
    Scenario("K01", "after an unknown write, the same value spelled differently runs again", "known_limit",
             (use(charge(5)), use(charge(5.0)), say("charged, I think")),
             done((("charge", 1, "unknown"), ("charge", 1, "done")),
                  (("charge", {"amount": 5}), ("charge", {"amount": 5.0}))),
             behaviours={"charge": (BOOM, Do())}),
)
