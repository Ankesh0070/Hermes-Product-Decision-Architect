"""The task tree of an orchestrated run: its budgets, its ledger and the states a task may be in. Plain data, no I/O.

Nothing here runs a model or a tool: orchestrator.py does, and docs/A5_RECURSIVE_ORCHESTRATION.md is the design of both. What the
ledger guarantees, whoever drives it:

  * depth, started tasks and children per task never exceed the policy;
  * a task with the signature of one of its ancestors, or of a task already started, can not be started;
  * a task only moves along the edges of the state model, and can not succeed over a child that did not;
  * what it is given to keep is signatures, counts and fixed words, never a task, an argument, a result or a model's words. It
    does not check the strings it is handed: that is the job of the code that drives it.
"""
import dataclasses
import hashlib
import unicodedata
from dataclasses import dataclass
from typing import Any, Optional

from secbase.core import screening

from .execution import CallState
from .types import HARD, Limits, RunResult, Stop

# the ceilings of the tree budget, and (floor, ceiling) of the policy numbers
TREE_HARD = {"max_steps": 100, "max_tool_calls": 500, "max_seconds": 3600.0, "max_chars": 5_000_000, "max_tokens": 20_000_000}
POLICY_BOUNDS = {"max_depth": (1, 4), "max_nodes": (2, 32), "max_children": (1, 8), "child_retries": (0, 2),
                 "max_task_chars": (1, HARD["max_task_chars"])}

SPAWN_REFUSALS = ("depth", "nodes", "children", "cycle", "duplicate", "tree_budget")
CHECKPOINT_REASONS = ("user", "tree_seconds", "tree_steps", "tree_tokens", "tokens_unreported", "tree_chars")


@dataclass(frozen=True)
class TreeBudget:
    """One budget for the whole tree. As in `Limits`, a zero, a negative number, a boolean or a value above the ceiling is refused."""
    max_steps: int = 24                    # model calls
    max_tool_calls: int = 48               # calls that reach the runner, delegations included
    max_seconds: float = 180.0             # wall clock
    max_chars: int = 400_000               # model text, tool results, delegated tasks
    max_tokens: Optional[int] = None       # None: not enforced

    def __post_init__(self):
        for name, ceiling in TREE_HARD.items():
            value = getattr(self, name)
            if name == "max_tokens" and value is None:
                continue
            whole = name != "max_seconds"
            if isinstance(value, bool) or not isinstance(value, int if whole else (int, float)):
                raise ValueError(f"{name} must be a number")
            if not (0 < value <= ceiling):               # one chain: NaN fails every comparison, as in Limits
                raise ValueError(f"{name} must be a finite number above 0 and at most {ceiling}")


@dataclass(frozen=True)
class RecursionPolicy:
    """How far a tree may grow and what a child may do."""
    max_depth: int = 1                     # the root is depth 0
    max_nodes: int = 6                     # started tasks, the root included
    max_children: int = 3                  # children one task may start
    child_retries: int = 0                 # further attempts of one child
    child_tools: frozenset = frozenset()   # what a child may call, by name
    child_limits: Limits = Limits(max_steps=6, max_tool_calls=12, max_seconds=60.0)
    max_task_chars: int = 600              # a delegated task

    def __post_init__(self):
        for name, (floor, ceiling) in POLICY_BOUNDS.items():
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or not floor <= value <= ceiling:
                raise ValueError(f"{name} must be a whole number from {floor} to {ceiling}")
        if isinstance(self.child_tools, str):
            raise ValueError("child_tools is a set of tool names, not one string")
        try:
            names = frozenset(self.child_tools)
        except TypeError:                  # None, a number, a list of lists: refused like every other wrong value
            raise ValueError("child_tools is a set of tool names") from None
        if not all(isinstance(name, str) for name in names):
            raise ValueError("child_tools holds tool names")
        object.__setattr__(self, "child_tools", names)
        if not isinstance(self.child_limits, Limits):
            raise ValueError("child_limits is a Limits")
        if self.child_limits.max_task_chars < self.max_task_chars:
            raise ValueError("child_limits.max_task_chars is smaller than max_task_chars: no child could read its task")


class TaskState:
    """Where a task is. A fixed set of words."""
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    INCOMPLETE = "incomplete"              # answered, but not everything it asked for was done
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    REFUSED = "refused"                    # asked for, never started
    ENDED = (SUCCEEDED, INCOMPLETE, FAILED, TIMED_OUT, CANCELLED)          # how a started task may end
    ALL = (RUNNING,) + ENDED + (REFUSED,)


def signature(task: Any) -> str:
    """What two tasks are compared by: SHA-256 of the text without invisible characters, NFKC, case folded, whitespace collapsed.
    "" when there is no text to compare, and "" matches nothing.

    This finds exact and near-exact repeats only. It is not what makes a tree end: the depth, task and budget limits are."""
    if not isinstance(task, str):
        return ""
    folded = unicodedata.normalize("NFKC", screening.strip_invisible(task)).casefold()
    plain = " ".join(folded.split())
    if not plain:
        return ""
    return hashlib.sha256(plain.encode("utf-8", "surrogatepass")).hexdigest()      # a model can produce a lone surrogate


@dataclass(frozen=True)
class AttemptRecord:
    """One attempt of one task: the run's own words and counts, no text of any kind."""
    n: int
    stop: str
    detail: str = ""
    steps: int = 0
    tool_calls: int = 0
    trace: tuple = ()                      # TraceStep
    call_records: tuple = ()               # CallRecord


def attempt_record(n: int, result: RunResult) -> AttemptRecord:
    """What the ledger keeps of a run. Its answer is left out."""
    return AttemptRecord(n, result.stop, result.detail, result.steps, result.tool_calls, result.trace, result.call_records)


@dataclass(frozen=True)
class TaskRecord:
    node: int                              # numbered in the order asked for; 1 is the root
    parent: Optional[int]
    depth: int
    signature: str                         # never the task
    state: str                             # one of TaskState.ALL
    reason: str = ""                       # a fixed word
    attempts: tuple = ()                   # AttemptRecord


class LedgerError(ValueError):
    """A move the state model does not have. A mistake in the code driving the ledger, never something a model can cause."""


class Ledger:
    """The tasks of one run, in the order they were asked for. Not shared between runs or threads."""

    def __init__(self, policy: RecursionPolicy, root_signature: str):
        self.policy = policy
        self._tasks = [TaskRecord(1, None, 0, root_signature, TaskState.RUNNING)]

    # ------------------------------------------------------------------------------------------------ reading
    def records(self) -> tuple:
        return tuple(self._tasks)

    def get(self, node: int) -> TaskRecord:
        if type(node) is not int or not 1 <= node <= len(self._tasks):
            raise LedgerError("no such task")
        return self._tasks[node - 1]

    def children(self, node: int) -> tuple:
        return tuple(task for task in self._tasks if task.parent == node)

    @property
    def started(self) -> int:
        return sum(task.state != TaskState.REFUSED for task in self._tasks)

    def _running(self, node: int) -> TaskRecord:
        task = self.get(node)
        if task.state != TaskState.RUNNING:
            raise LedgerError("the task is not running")
        return task

    def _chain(self, node: int):
        """The task and its ancestors, up to the root."""
        while node is not None:
            task = self.get(node)
            yield task
            node = task.parent

    # ------------------------------------------------------------------------------------------------ spawning
    def refusal(self, parent: int, child_signature: str) -> str:
        """Why `parent` may not start this child now ("" when it may). The tree budget is not the ledger's to know."""
        task = self._running(parent)
        if task.depth >= self.policy.max_depth:
            return "depth"
        if self.started >= self.policy.max_nodes:
            return "nodes"
        if sum(child.state != TaskState.REFUSED for child in self.children(parent)) >= self.policy.max_children:
            return "children"
        if child_signature:
            if any(ancestor.signature == child_signature for ancestor in self._chain(parent)):
                return "cycle"
            if any(other.signature == child_signature and other.state != TaskState.REFUSED for other in self._tasks):
                return "duplicate"
        return ""

    def start(self, parent: int, child_signature: str) -> TaskRecord:
        why = self.refusal(parent, child_signature)
        if why:
            raise LedgerError(why)
        return self._add(parent, child_signature, TaskState.RUNNING, "")

    def refuse(self, parent: int, child_signature: str, reason: str) -> TaskRecord:
        """A request that was turned down is kept, but is not a started task: it counts against no limit of the policy."""
        if reason not in SPAWN_REFUSALS:
            raise LedgerError("not a reason to refuse a task")
        self._running(parent)
        return self._add(parent, child_signature, TaskState.REFUSED, reason)

    def _add(self, parent: int, child_signature: str, state: str, reason: str) -> TaskRecord:
        task = TaskRecord(len(self._tasks) + 1, parent, self.get(parent).depth + 1, child_signature, state, reason)
        self._tasks.append(task)
        return task

    # ------------------------------------------------------------------------------------------------ ending and retrying
    def finish(self, node: int, state: str, reason: str = "", attempt: Optional[AttemptRecord] = None) -> TaskRecord:
        task = self._running(node)
        if state not in TaskState.ENDED:
            raise LedgerError("a started task can not end in that state")
        children = self.children(node)
        if any(child.state == TaskState.RUNNING for child in children):
            raise LedgerError("a child is still running")
        if state == TaskState.SUCCEEDED and any(child.state != TaskState.SUCCEEDED for child in children):
            raise LedgerError("a task can not succeed over a child that did not")
        attempts = task.attempts
        if attempt is not None:
            if attempt.n != len(attempts) + 1:
                raise LedgerError("attempts are numbered in order")
            attempts = attempts + (attempt,)
        return self._set(node, state=state, reason=reason, attempts=attempts)

    def can_retry(self, node: int) -> bool:
        """A child whose model call failed, that started nothing, has a retry left and whose parent is still there. That its tools
        change nothing is checked when the orchestrator is built; whether the tree can afford it is the checkpoint's question."""
        task = self.get(node)
        if task.parent is None or task.state != TaskState.FAILED or task.reason != "model_failed" or not task.attempts:
            return False
        last = task.attempts[-1]
        return (last.stop == Stop.ERROR and last.detail == "model_failed"
                and len(task.attempts) <= self.policy.child_retries
                and all(child.state == TaskState.REFUSED for child in self.children(node))
                and self.get(task.parent).state == TaskState.RUNNING)

    def retry(self, node: int) -> TaskRecord:
        if not self.can_retry(node):
            raise LedgerError("this task may not be tried again")
        return self._set(node, state=TaskState.RUNNING, reason="")

    def _set(self, node: int, **changes: Any) -> TaskRecord:
        self._tasks[node - 1] = dataclasses.replace(self.get(node), **changes)
        return self._tasks[node - 1]


def _unfinished(records: tuple) -> bool:
    """Did something a run asked for not get done? A call that may or may not have happened, a result that can not be used, or a
    tool whose last call was refused or failed."""
    last: dict = {}
    for record in records:
        if record.state == CallState.UNKNOWN or record.withheld:
            return True
        last[record.tool] = record.state
    return any(state in (CallState.REFUSED, CallState.FAILED) for state in last.values())


def node_outcome(result: RunResult, checkpoint: str = "", children: tuple = ()) -> tuple:
    """(state, reason) for a task whose run ended. `checkpoint` is the word with which the tree stopped this task ("" when it did
    not); `children` are the task's child records."""
    if checkpoint and checkpoint not in CHECKPOINT_REASONS:
        raise LedgerError("not a checkpoint reason")
    if result.stop == Stop.DONE:
        if _unfinished(result.call_records) or any(child.state != TaskState.SUCCEEDED for child in children):
            return TaskState.INCOMPLETE, "incomplete"
        return TaskState.SUCCEEDED, ""
    if checkpoint == "user":
        return TaskState.CANCELLED, "user"
    if checkpoint == "tree_seconds":
        return TaskState.TIMED_OUT, checkpoint
    if checkpoint:
        return TaskState.FAILED, checkpoint
    if result.stop == Stop.BUDGET and result.detail == "seconds":
        return TaskState.TIMED_OUT, "seconds"
    if result.stop == Stop.CANCELLED:
        return TaskState.CANCELLED, result.detail
    return TaskState.FAILED, result.detail


def tree_stop(result: RunResult, checkpoint: str, tasks: tuple) -> tuple:
    """(stop, detail) of the whole tree. `result` is the root's run and `checkpoint` the word that stopped the root, "" if none."""
    if checkpoint and checkpoint not in CHECKPOINT_REASONS:
        raise LedgerError("not a checkpoint reason")
    if result.stop == Stop.DONE:
        if any(task.state != TaskState.SUCCEEDED for task in tasks):
            return Stop.DONE, "incomplete"
        return Stop.DONE, result.detail
    if checkpoint == "user":
        return Stop.CANCELLED, "cancelled"
    if checkpoint == "tokens_unreported":
        return Stop.ERROR, checkpoint
    if checkpoint:
        return Stop.BUDGET, checkpoint
    return result.stop, result.detail


@dataclass(frozen=True)
class TreeResult:
    """A whole orchestrated run. `ok` is the thing to look at: the root's own `result.ok` does not know about the other tasks."""
    result: RunResult                      # the root's, unchanged
    stop: str                              # one of Stop.ALL
    detail: str = ""
    tasks: tuple = ()                      # TaskRecord
    steps: int = 0
    tool_calls: int = 0
    chars: int = 0
    tokens: int = 0
    seconds: float = 0.0
    run_id: str = ""                       # with an action journal: the record of this orchestrated run
    completion: str = ""                   # with an action journal: what the writes of the whole tree add up to

    @property
    def text(self) -> str:
        return self.result.text

    @property
    def ok(self) -> bool:
        """A final answer, every task that was asked for succeeded and, with a journal, no write is left short of verified."""
        return (self.stop == Stop.DONE and bool(self.tasks) and all(task.state == TaskState.SUCCEEDED for task in self.tasks)
                and self.completion in ("", "completed", "no_write"))


__all__ = ["TreeBudget", "RecursionPolicy", "TaskState", "TaskRecord", "AttemptRecord", "TreeResult", "Ledger", "LedgerError",
           "signature", "attempt_record", "node_outcome", "tree_stop", "SPAWN_REFUSALS", "CHECKPOINT_REASONS", "TREE_HARD",
           "POLICY_BOUNDS"]
