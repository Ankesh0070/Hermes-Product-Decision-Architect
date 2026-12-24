"""Two small tasks with made-up data and one read-only tool, under fixed limits (agent/docs/A6_CHAT_ADAPTER.md, section 8).

Every limit that decides whether a request is sent is here and is checked before sending. Nothing is written to a file and no
model text is printed: a report holds fixed words, names and numbers.
"""
from dataclasses import dataclass
from typing import Callable

from hermes_agent import (DELEGATE_PERMISSION, ExecutionPolicy, Limits, Orchestrator, RecursionPolicy, TaskState, TreeBudget,
                          report_tokens)
from hermes_chat_adapter import GEMINI, GROQ, ChatModel, Profile
from secbase.core import events
from secbase.core.tools import Param, Tool, ToolRegistry, ToolRunner

MODELS = {GROQ.name: "openai/gpt-oss-20b", GEMINI.name: "gemini-3.5-flash-lite"}
# USD per million tokens (input, output), the paid list price. Output includes thinking for Gemini; Groq's pages do not say.
PRICES = {GROQ.name: (0.17, 0.36), GEMINI.name: (0.30, 2.50)}
PRICES_CHECKED = "2026-12-24"

MAX_REQUESTS = 6                                      # per provider, a retry too
MAX_FAILED = 2                                        # the second failed request stops the run
MAX_TOKENS = 1024                                     # output tokens of one request
TIMEOUT_S = 30.0
# one of these stops the run at once: the next request would fail the same way, or nobody knows what it cost
FATAL = ("auth", "billing", "invalid_request", "timeout")

BUDGET = TreeBudget(max_steps=8, max_tool_calls=8, max_seconds=90.0, max_tokens=20_000)
LIMITS = Limits(max_steps=8, max_tool_calls=8, max_seconds=90.0)
POLICY = RecursionPolicy(max_depth=1, max_nodes=2, max_children=1, child_retries=0, child_tools=frozenset({"look"}),
                         child_limits=Limits(max_steps=4, max_tool_calls=4, max_seconds=60.0))
EXECUTION = ExecutionPolicy(read_only_tools=frozenset({"look"}), model_retries=1)

DATA = {"alpha": "amber-42", "bravo": "cobalt-7"}                     # made up


@dataclass(frozen=True)
class Principal:
    id: str
    permissions: frozenset


@dataclass(frozen=True)
class Task:
    id: str
    title: str
    prompt: str
    key: str
    delegates: bool = False


TASKS = (
    Task("S1", "one lookup, then an answer",
         "Use the look tool to look up the key alpha, then reply with exactly the value it returned.", "alpha"),
    Task("S2", "a lookup delegated to one child",
         "Use the delegate_task tool to ask a helper to look up the key bravo, then reply with exactly the value the helper "
         "returned. Do not use the look tool yourself.", "bravo", delegates=True),
)


class Meter:
    """Stands between the model and the client. It counts, it refuses to send, and it reports each call's tokens to the tree."""

    def __init__(self, client):
        self.client = client
        self.sent = self.failed = self.retries = 0
        self.stopped = ""                             # why nothing more is sent
        self.infos: list = []                         # CallInfo of the calls that were sent
        self._noted = 0
        self._after_failure = False

    def create(self, request: dict) -> dict:
        if not self.stopped and self.sent >= MAX_REQUESTS:
            self.stopped = "the request cap"
        if self.stopped:
            raise RuntimeError("not sent")
        self.sent += 1
        if self._after_failure:
            self.retries += 1
            self._after_failure = False
        return self.client.create(request)

    def note(self, info) -> None:
        """`ChatModel`'s `on_call`. Runs inside the model call, so the tokens reach the tree that made it."""
        if self.sent == self._noted:
            return                                    # nothing went out: the tree gets no report and stops
        self._noted = self.sent
        self.infos.append(info)
        produced = max(info.output_tokens, info.total_tokens - info.input_tokens)       # thinking, however it is counted
        used = info.input_tokens + produced
        if info.error_kind:
            self.failed += 1
            self._after_failure = True
            if info.error_kind in FATAL:
                self._stop(f"a request failed: {info.error_kind}")
            elif self.failed >= MAX_FAILED:
                self._stop("a second request failed")
        if produced > MAX_TOKENS:
            self._stop("a reply was longer than the output limit")
        if used > 0:
            report_tokens(used)
        elif info.error_kind and not self.stopped:
            report_tokens(MAX_TOKENS)                 # a failed call that reports nothing: charged, so it can be tried once
        # a reply that was read and reports no usage is not charged here: the tree discards it and stops

    def _stop(self, why: str) -> None:
        self.stopped = self.stopped or why


@dataclass
class Outcome:
    task: Task
    status: str                                       # "ok", "not as expected" or "child path not exercised"
    stop: str
    detail: str
    requests: int
    tool_calls: int
    tasks: int
    seconds: float


def run_task(task: Task, profile: Profile, meter: Meter) -> Outcome:
    looked: list = []

    def look(key: str) -> str:
        looked.append(key)
        return DATA.get(key, "not found")

    registry = ToolRegistry()
    registry.register(Tool("look", "read", {"key": Param("str", max_len=40)}, look))
    log = events.SecurityLog(events.MemorySink())
    runner = ToolRunner(registry, authorize=lambda who, permission: permission in who.permissions, log=log)
    model = ChatModel(meter, profile=profile, model=MODELS[profile.name], max_tokens=MAX_TOKENS, effort="low",
                      on_call=meter.note)
    agent = Orchestrator(model, runner, budget=BUDGET, policy=POLICY, limits=LIMITS, execution=EXECUTION, log=log,
                         tool_help={"look": "Look up one key and return what is stored for it."})
    allowed = {"read", DELEGATE_PERMISSION} if task.delegates else {"read"}
    sent = meter.sent
    tree = agent.run(Principal("smoke", frozenset(allowed)), task.prompt)

    children = [record for record in tree.tasks if record.parent is not None and record.state != TaskState.REFUSED]
    answered = tree.ok and task.key in looked and DATA[task.key] in tree.text
    if task.delegates:                                # the lookup has to be the child's, not the parent's
        answered = answered and any(record.tool == "look" for child in children for attempt in child.attempts
                                    for record in attempt.call_records)
    if task.delegates and tree.ok and not children:
        status = "child path not exercised"
    else:
        status = "ok" if answered else "not as expected"
    return Outcome(task, status, tree.stop, tree.detail, meter.sent - sent, tree.tool_calls, len(tree.tasks), tree.seconds)


def run_all(profile: Profile, meter: Meter, on_task: Callable[[Outcome], None]) -> list:
    outcomes: list = []
    for task in TASKS:
        if meter.stopped:
            break
        outcome = run_task(task, profile, meter)
        outcomes.append(outcome)
        on_task(outcome)
    return outcomes


def counted(values) -> str:
    out: dict = {}
    for value in values:
        out[value] = out.get(value, 0) + 1
    return ", ".join(f"{name}={number}" for name, number in sorted(out.items())) or "none"


def summary(profile: Profile, meter: Meter) -> list:
    """The lines under the tasks."""
    infos = meter.infos
    spent_in = sum(info.input_tokens for info in infos)
    spent_out = sum(max(info.output_tokens, info.total_tokens - info.input_tokens) for info in infos)
    price_in, price_out = PRICES[profile.name]
    silent = sum(not (info.input_tokens or info.output_tokens or info.total_tokens) for info in infos)
    return [
        f"requests sent: {meter.sent} of {MAX_REQUESTS}; failed: {meter.failed}; retries: {meter.retries}",
        f"served by: {counted(info.model for info in infos)}",
        f"finish reasons: {counted(info.finish_reason or '(no reply)' for info in infos)}",
        f"failed calls by kind: {counted(info.error_kind for info in infos if info.error_kind)}",
        f"tokens: input {spent_in}, output {spent_out} (of which reasoning, as reported: "
        f"{sum(info.reasoning_tokens for info in infos)}); requests with no usage reported: {silent}",
        f"seconds in requests: {sum(info.seconds for info in infos):.1f}",
        f"estimated cost: USD {(spent_in * price_in + spent_out * price_out) / 1_000_000:.6f} at the paid list price "
        f"(checked {PRICES_CHECKED}); requests with no usage are not in it",
    ]
