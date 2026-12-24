"""Controlled recursive orchestration: one run may hand a part of its task to a child run.

docs/A5_RECURSIVE_ORCHESTRATION.md is the design. A child is the same `Agent` loop with fewer tools. It is
started by one tool, `delegate_task`, so the allow-list, the caller's permission, strict arguments, redaction and screening apply to
it as to any tool. Three things stand around every task of the tree, and none of them can allow what `ToolRunner` refuses:

    model gate   counts every model call and the text of every reply, and asks for a token report when tokens are budgeted
    runner gate  counts the calls that reach the runner, and refuses a child that a rule or the budget does not allow
    checkpoint   the `cancel` of every run: the user's stop, the tree's deadline, its model calls, its tokens and its text

The core can not measure tokens: the application reports them with `report_tokens`, from inside the model call. With a token budget
set, a call that reports nothing stops the tree and its reply is not used.

What it does not do: run children side by side, interrupt a call that is already running, notice that two differently worded tasks
are the same, or check that a child's answer is true.
"""
import contextvars
import copy
import dataclasses
import json
import secrets
import time
from typing import Any, Callable, Mapping, Optional

from secbase.core import events, outputguard
from secbase.core.tools import Param, Tool, ToolDenied, ToolRegistry, ToolRunner
from secbase.profile import Profile

from .approval import PlanPolicy
from .execution import ExecutionPolicy
from .loop import BASE_PROMPT, Agent
from .tasktree import (Ledger, RecursionPolicy, TaskState, TreeBudget, TreeResult, attempt_record, node_outcome, signature,
                       tree_stop)
from .types import Limits, Stop, ToolCall, Turn

DELEGATE_TOOL = "delegate_task"
DELEGATE_PERMISSION = "agent.delegate"
DELEGATE_HELP = "Give one self-contained part of the task to a helper that can only read. It returns text."

# the tree's own events: kinds and counts only, under the root's correlation id (the events of each run still occur)
CHILD_SPAWN_REFUSED = "CHILD_SPAWN_REFUSED"
CHILD_NOT_SUCCEEDED = "CHILD_NOT_SUCCEEDED"
TREE_STOPPED = "TREE_STOPPED"

# What stands in for a reply that reported no tokens. The checkpoint is asked before any call is made, and has stopped the tree by
# then, so this is never run: it only makes sure that the run ends as cancelled and that nothing of the reply is used.
_DISCARDED = Turn("", (ToolCall("discarded_reply", {}),))

_TREE = contextvars.ContextVar("hermes_agent_tree", default=None)


def report_tokens(count: int) -> None:
    """Charge the tree that is running in this context. Outside a tree it does nothing. A count that is not a whole number of at
    least 0 is no report. A report made from a thread that does not carry the context does not arrive."""
    tree = _TREE.get()
    if tree is None or isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return
    tree.tokens += count
    tree.reports += 1


def _principal_id(principal: Any) -> Optional[str]:
    return None if principal is None else str(getattr(principal, "id", principal))[:64]


def _reply_chars(turn: Any) -> int:
    """The text one reply adds to the tree. What can not be measured here is not accepted by the loop either."""
    if not isinstance(turn, Turn):
        return 0
    total = sum(len(part) for part in (turn.text, turn.provider_state) if isinstance(part, str))
    for call in turn.tool_calls if isinstance(turn.tool_calls, tuple) else ():
        if isinstance(call, ToolCall):
            try:
                total += len(json.dumps(dict(call.arguments), separators=(",", ":")))
            except Exception:                        # noqa: BLE001 - the loop refuses these arguments
                pass
    return total


class _Tree:
    """What the tasks of one run share. Never shared between runs or threads."""

    def __init__(self, budget: TreeBudget, ledger: Ledger, clock: Callable[[], float], seconds: float,
                 cancel: Optional[Callable[[], bool]], cid: str):
        self.budget, self.ledger, self.clock, self.seconds, self.cancel, self.cid = budget, ledger, clock, seconds, cancel, cid
        self.start = clock()
        self.steps = self.tool_calls = self.chars = 0
        self.tokens = self.reports = 0
        self.stopped = ""                            # the word that stopped the whole tree

    def left(self) -> float:
        return self.seconds - (self.clock() - self.start)

    def stop_reason(self) -> str:
        """Why the whole tree has to stop, "" while nothing says so. Once given, it stays."""
        if not self.stopped:
            if self._cancelled():
                self.stopped = "user"
            elif self.clock() - self.start > self.seconds:
                self.stopped = "tree_seconds"
            elif self.budget.max_tokens is not None and self.tokens >= self.budget.max_tokens:
                self.stopped = "tree_tokens"
            elif self.chars > self.budget.max_chars:
                self.stopped = "tree_chars"
        return self.stopped

    def _cancelled(self) -> bool:
        if self.cancel is None:
            return False
        try:
            return bool(self.cancel())
        except Exception:                            # noqa: BLE001 - a cancel check that fails is a request to stop
            return True


class _Node:
    """One task while it runs."""

    def __init__(self, tree: _Tree, number: int, depth: int):
        self.tree, self.number, self.depth = tree, number, depth
        self.stopped = ""                            # the word the checkpoint gave this task

    def checkpoint(self) -> bool:
        """The `cancel` of this task's run. One model call is kept back for every ancestor, so that each can still answer."""
        why = self.tree.stop_reason()
        if not why and self.tree.steps >= self.tree.budget.max_steps - self.depth:
            why = "tree_steps"
        if why:
            self.stopped = why
        return bool(why)


class _Gate:
    """In front of one task's `ToolRunner`, with the attributes `Agent` uses. It refuses or passes on; it never allows."""

    def __init__(self, node: _Node, runner: ToolRunner, permission: str, max_task_chars: int, log: Optional[events.SecurityLog],
                 tree_log: Optional[events.SecurityLog]):
        self.node, self.inner, self.permission, self.max_task_chars, self.log = node, runner, permission, max_task_chars, log
        self.tree_log = tree_log
        self.registry, self.authorize, self.profile = runner.registry, runner.authorize, runner.profile

    def run(self, principal: Any, call: Any, *, correlation_id: str = "") -> Any:
        tree = self.node.tree
        name = call["name"]
        task = self._delegation(principal, call)
        if task is not None:
            child = signature(task)
            why = tree.ledger.refusal(self.node.number, child) or ("" if self._affordable(task) else "tree_budget")
            if why:
                tree.ledger.refuse(self.node.number, child, why)
                if self.tree_log:
                    self.tree_log.record(CHILD_SPAWN_REFUSED, correlation_id=tree.cid, principal_id=_principal_id(principal),
                                         depth=self.node.depth + 1, reason=why)
                raise self._deny(why, principal, correlation_id, name)
        elif tree.tool_calls >= tree.budget.max_tool_calls:
            raise self._deny("tree_tool_calls", principal, correlation_id, name)
        tree.tool_calls += 1
        if self.registry.get(name) is None:
            # asked here too: a runner class that keeps its own table must not reach past this task's tools
            raise self._deny("unknown_tool", principal, correlation_id, name)
        result = self.inner.run(principal, call, correlation_id=correlation_id)
        tree.chars += len(result.text)
        return result

    def _delegation(self, principal: Any, call: Any) -> Optional[str]:
        """The task asked for, when this is a well-formed delegation by a caller who may delegate. Else None: the runner says no."""
        if call["name"] != DELEGATE_TOOL or principal is None:
            return None
        arguments = call.get("arguments")
        if not isinstance(arguments, dict) or set(arguments) != {"task"}:
            return None
        task = arguments["task"]
        if not isinstance(task, str) or len(task) > self.max_task_chars or "\x00" in task:
            return None
        try:
            allowed = bool(self.authorize(principal, self.permission))
        except Exception:                            # noqa: BLE001 - the runner asks again and fails as it does today
            return None
        return task if allowed else None

    def _affordable(self, task: str) -> bool:
        """Is there a model call for a child (its ancestors keep theirs), a tool call to ask with, room for the task, and time?"""
        tree = self.node.tree
        budget = tree.budget
        return (not tree.stop_reason()
                and tree.steps < budget.max_steps - (self.node.depth + 1)
                and tree.tool_calls < budget.max_tool_calls
                and tree.chars + len(task) <= budget.max_chars)

    def _deny(self, reason: str, principal: Any, cid: str, name: str) -> ToolDenied:
        if self.log:
            self.log.record(events.TOOL_DENIED, correlation_id=cid, principal_id=_principal_id(principal),
                            reason=reason, tool=name if name in self.registry.names else "(unknown)")
        return ToolDenied(reason)


class Orchestrator:
    """An agent that may delegate. `run` is safe to call from several threads at once: each call has its own tree.

    The tools are the ones the runner holds when this is built; a tool registered later is not seen. Who may delegate is decided by
    the runner's `authorize`, like any permission: nobody may unless the application grants `delegate_permission`.
    """

    def __init__(self, model: Callable[[str, tuple, tuple], Turn], runner: ToolRunner, *, budget: TreeBudget = TreeBudget(),
                 policy: RecursionPolicy = RecursionPolicy(), limits: Limits = Limits(),
                 execution: ExecutionPolicy = ExecutionPolicy(), plan_policy: PlanPolicy = PlanPolicy(),
                 delegate_permission: str = DELEGATE_PERMISSION, system_prompt: str = BASE_PROMPT,
                 guard_factory: Optional[Callable[[], outputguard.OutputGuard]] = None,
                 log: Optional[events.SecurityLog] = None, profile: Optional[Profile] = None,
                 tool_help: Optional[Mapping[str, str]] = None, clock: Callable[[], float] = time.monotonic):
        if not isinstance(runner, ToolRunner):
            raise ValueError("runner is a ToolRunner")
        if not isinstance(budget, TreeBudget) or not isinstance(policy, RecursionPolicy) or not isinstance(limits, Limits):
            raise ValueError("budget is a TreeBudget, policy a RecursionPolicy and limits a Limits")
        if not isinstance(delegate_permission, str) or not delegate_permission:
            raise ValueError("delegate_permission is a permission name")
        tools = {name: runner.registry.get(name) for name in runner.registry.names}
        if DELEGATE_TOOL in tools:
            raise ValueError(f"the runner already has a tool named {DELEGATE_TOOL}")
        if DELEGATE_TOOL in execution.read_only_tools:
            raise ValueError(f"{DELEGATE_TOOL} can not be listed as read-only")
        for name in sorted(policy.child_tools):
            if name not in tools:
                raise ValueError(f"child tool {name!r} is not a tool of the runner")
            if name not in execution.read_only_tools:
                raise ValueError(f"child tool {name!r} is not listed as read-only")
        for name in sorted(tools):                   # child tools are among these
            if plan_policy.needs_approval(tools[name].permission):
                raise ValueError(f"tool {name!r} needs approval, and nothing in an orchestrated run asks for it")

        self.model, self.runner, self.budget, self.policy, self.limits = model, runner, budget, policy, limits
        self.execution, self.delegate_permission, self.system_prompt = execution, delegate_permission, system_prompt
        self.guard_factory, self.log, self.profile, self.clock = guard_factory, log, profile, clock
        self.tool_help = {**(tool_help or {}), DELEGATE_TOOL: DELEGATE_HELP}
        self._tools = tools

    # ------------------------------------------------------------------------------------------------ the run
    def run(self, principal: Any, task: Any, *, correlation_id: str = "",
            cancel: Optional[Callable[[], bool]] = None) -> TreeResult:
        if _TREE.get() is not None:
            raise RuntimeError("a task tree is already running here: there is no tree inside a tree")
        cid = correlation_id or secrets.token_hex(8)
        ledger = Ledger(self.policy, signature(task))
        tree = _Tree(self.budget, ledger, self.clock, min(self.limits.max_seconds, self.budget.max_seconds), cancel, cid)
        token = _TREE.set(tree)
        try:
            result, stopped = self._run_task(tree, 1, 0, principal, task)
        finally:
            _TREE.reset(token)
        tasks = ledger.records()
        stop, detail = tree_stop(result, stopped, tasks)
        why = tree.stopped or stopped                # a stop of the whole tree, or the one that ended the root
        if why:
            self._event(TREE_STOPPED, tree, principal, reason=why, steps=tree.steps, tool_calls=tree.tool_calls)
        return TreeResult(result, stop, detail, tasks, steps=tree.steps, tool_calls=tree.tool_calls, chars=tree.chars,
                          tokens=tree.tokens, seconds=round(max(0.0, self.clock() - tree.start), 3))

    def _run_task(self, tree: _Tree, number: int, depth: int, principal: Any, task: Any) -> tuple:
        """One task's attempts, written into the ledger: (the last RunResult, the word the checkpoint stopped it with, or "").
        A child is tried again only when the ledger allows it and the checkpoint still allows a call; the root never."""
        attempt = 1
        while True:
            node = _Node(tree, number, depth)
            result = self._agent(node, self._limits(tree, depth)).run(principal, task, correlation_id=tree.cid,
                                                                      cancel=node.checkpoint)
            stopped = node.stopped if result.stop == Stop.CANCELLED else ""
            state, reason = node_outcome(result, stopped, tree.ledger.children(number))
            tree.ledger.finish(number, state, reason, attempt_record(attempt, result))
            if not tree.ledger.can_retry(number) or node.checkpoint():
                return result, stopped
            tree.ledger.retry(number)
            attempt += 1

    def _limits(self, tree: _Tree, depth: int) -> Limits:
        """The root's are the application's. A child gets its own, and never more time than the tree has left."""
        if depth == 0:
            return self.limits
        allowed = self.policy.child_limits
        return dataclasses.replace(allowed, max_seconds=min(allowed.max_seconds, max(tree.left(), 0.001)))

    # ------------------------------------------------------------------------------------------------ one task's pieces
    def _agent(self, node: _Node, limits: Limits) -> Agent:
        """A loop of its own for this task: its own allow-list, and the application's authorisation, log and rate limiter."""
        registry = ToolRegistry()
        for name in sorted(self._tools if node.depth == 0 else self.policy.child_tools):
            registry.register(self._tools[name])
        if node.depth < self.policy.max_depth:
            registry.register(Tool(DELEGATE_TOOL, self.delegate_permission,
                                   {"task": Param("str", max_len=self.policy.max_task_chars)}, self._delegate_from(node),
                                   with_principal=True))
        runner = copy.copy(self.runner)              # the same class, so a check an application added to `run` still applies
        runner.registry = registry
        gate = _Gate(node, runner, self.delegate_permission, self.policy.max_task_chars, self.runner.log or self.log, self.log)
        guard = self.guard_factory() if self.guard_factory else None
        return Agent(self._counted_model(node.tree), gate, system_prompt=self.system_prompt, limits=limits, guard=guard,
                     log=self.log, profile=self.profile, tool_help=self.tool_help, clock=self.clock, execution=self.execution)

    def _counted_model(self, tree: _Tree) -> Callable[[str, tuple, tuple], Any]:
        def model(system: str, transcript: tuple, tools: tuple) -> Any:
            tree.steps += 1                          # every attempt, a retry too
            reports, silent = tree.reports, False
            try:
                turn = self.model(system, transcript, tools)
            finally:                                 # a call that raised may have been paid for as well
                silent = tree.budget.max_tokens is not None and tree.reports == reports
                if silent:
                    tree.stopped = tree.stopped or "tokens_unreported"
            tree.chars += _reply_chars(turn)
            return _DISCARDED if silent else turn
        return model

    def _delegate_from(self, parent: _Node) -> Callable[..., str]:
        """The handler of `delegate_task` for one parent. A child that did not succeed is a fixed refusal, and its text is dropped."""
        def delegate(principal: Any, task: str) -> str:
            tree = parent.tree
            child = tree.ledger.start(parent.number, signature(task))
            tree.chars += len(task)
            try:
                result, _stopped = self._run_task(tree, child.node, child.depth, principal, task)
            except Exception:
                tree.ledger.finish(child.node, TaskState.FAILED, "internal")
                self._not_succeeded(tree, child.node, principal)
                raise
            if tree.ledger.get(child.node).state != TaskState.SUCCEEDED:
                self._not_succeeded(tree, child.node, principal)
                raise ToolDenied("child_not_succeeded")
            return result.text
        return delegate

    def _not_succeeded(self, tree: _Tree, number: int, principal: Any) -> None:
        task = tree.ledger.get(number)
        self._event(CHILD_NOT_SUCCEEDED, tree, principal, node=task.node, depth=task.depth, state=task.state, reason=task.reason)

    def _event(self, type_: str, tree: _Tree, principal: Any, **detail) -> None:
        if self.log:
            self.log.record(type_, correlation_id=tree.cid, principal_id=_principal_id(principal), **detail)


__all__ = ["Orchestrator", "report_tokens", "DELEGATE_TOOL", "DELEGATE_PERMISSION", "DELEGATE_HELP", "CHILD_SPAWN_REFUSED",
           "CHILD_NOT_SUCCEEDED", "TREE_STOPPED"]
