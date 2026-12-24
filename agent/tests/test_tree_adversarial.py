"""A model that does anything at all, many times over (RT26). Whatever it does, the limits and the ledger's rules hold.

Every run is made from its seed alone: a failure names the seed, and that seed fails again."""
import random

from hermes_agent import (ExecutionPolicy, RecursionPolicy, Stop, TaskState, ToolCall, TreeBudget, Turn, report_tokens)
from hermes_agent.testing import say, use

from helpers import INJECTION, SECRET, Clock
from tree_helpers import BOSS, PLAIN, READ_ONLY, TASK, Tree

SEEDS = range(600)
PARTS = (TASK, "Part A.", "part   a.", "Part B.", "Part C.", "Part D.", "Part E.", INJECTION, "x" * 700, "", SECRET)
CHILD_TOOLS = ("lookup", "boom", "slow", "big", "leak")


class Adversary:
    def __init__(self, seed: int, clock: Clock):
        self.random, self.clock = random.Random(seed), clock
        self.cancelled = False
        self.started: list = []                    # the clock at the start of every model call
        self.calls_after_cancel = 0

    def tool_call(self):
        pick = self.random.choice
        kind = self.random.randrange(8)
        if kind < 4:
            return ToolCall("delegate_task", {"task": pick(PARTS)})
        if kind == 4:
            return ToolCall("lookup", {"key": pick("abcdef")})
        if kind == 5:
            return ToolCall(pick(("boom", "slow", "big", "leak", "rare")), {})
        if kind == 6:
            return ToolCall(pick(("nothing", "delegate_task", "lookup")), pick(({}, {"task": 7}, {"key": "k", "more": 1})))
        return ToolCall("delegate_task", {"task": "Part %d." % self.random.randrange(40)})

    def __call__(self, system, transcript, tools):
        self.calls_after_cancel += self.cancelled
        self.started.append(self.clock.now)
        if self.random.random() < 0.97:
            report_tokens(self.random.randrange(30))
        if self.random.random() < 0.02:
            self.cancelled = True
        self.clock.advance(self.random.choice((0, 0, 0, 1, 7)))
        kind = self.random.randrange(20)
        if kind == 0:
            raise RuntimeError("provider down")
        if kind == 1:
            return self.random.choice((None, "text", Turn(""), Turn("", [1])))
        if kind < 7:
            return say("answer " + str(self.random.randrange(100)))
        calls = [self.tool_call() for _ in range(self.random.choice((1, 1, 1, 2, 3, 4)))]
        return use(*calls)


def settings(rnd: random.Random) -> dict:
    policy = RecursionPolicy(max_depth=rnd.randint(1, 4), max_nodes=rnd.randint(2, 8), max_children=rnd.randint(1, 4),
                             child_retries=rnd.randint(0, 2),
                             child_tools=frozenset(rnd.sample(CHILD_TOOLS, rnd.randint(1, len(CHILD_TOOLS)))))
    budget = TreeBudget(max_steps=rnd.randint(1, 20), max_tool_calls=rnd.randint(1, 20), max_seconds=rnd.choice((20, 60, 500)),
                        max_chars=rnd.choice((300, 3000, 400_000)), max_tokens=rnd.choice((None, None, 100, 2000)))
    execution = ExecutionPolicy(read_only_tools=READ_ONLY, model_retries=rnd.randint(0, 1), tool_retries=rnd.randint(0, 1))
    return {"policy": policy, "budget": budget, "execution": execution}


def check(result, model, t, policy, budget) -> None:
    tasks = result.tasks
    started = [task for task in tasks if task.state != TaskState.REFUSED]
    by_node = {task.node: task for task in tasks}
    # INV4: how far the tree grew
    assert len(started) <= policy.max_nodes and all(task.depth <= policy.max_depth for task in started)
    for task in started:
        assert sum(child.parent == task.node for child in started) <= policy.max_children
        assert len(task.attempts) <= (1 if task.parent is None else policy.child_retries + 1)
    # INV5: the budget
    assert len(model.started) == result.steps <= budget.max_steps
    assert result.tool_calls <= budget.max_tool_calls
    assert len(t.calls) + len(started) - 1 <= result.tool_calls
    deadline = 1000.0 + min(120.0, budget.max_seconds)
    assert all(when <= deadline for when in model.started)
    assert model.calls_after_cancel == 0
    # INV6: no cycle, no task twice
    signatures = [task.signature for task in started if task.signature]
    assert len(signatures) == len(set(signatures))
    for task in started:
        above = task.parent
        while above is not None:
            assert not task.signature or by_node[above].signature != task.signature
            above = by_node[above].parent
    # INV9 and INV10
    assert result.ok == (result.stop == Stop.DONE and all(task.state == TaskState.SUCCEEDED for task in tasks))
    assert all(task.state in TaskState.ENDED + (TaskState.REFUSED,) for task in tasks)
    # INV11: kinds, counts and signatures only
    kept = repr(tasks)
    assert "Part " not in kept and SECRET not in kept and "answer " not in kept
    assert SECRET not in repr([e.as_dict() for e in t.sink.events])


def test_no_seed_breaks_a_limit_or_a_rule():
    states, reasons, details, attempts = set(), set(), set(), set()
    for seed in SEEDS:
        clock = Clock()
        model = Adversary(seed, clock)
        chosen = settings(random.Random(seed + 10_000))
        t = Tree(model=model, clock=clock, **chosen)
        try:
            result = t.run(principal=PLAIN if seed % 23 == 0 else BOSS, cancel=lambda: model.cancelled)
            check(result, model, t, chosen["policy"], chosen["budget"])
        except Exception as err:
            raise AssertionError(f"seed {seed}") from err
        states |= {task.state for task in result.tasks}
        reasons |= {task.reason for task in result.tasks}
        details.add(result.detail)
        attempts |= {len(task.attempts) for task in result.tasks}

    # the runs did reach what they are meant to test
    assert states == set(TaskState.ENDED) | {TaskState.REFUSED}
    assert reasons >= {"depth", "nodes", "children", "cycle", "duplicate", "tree_budget", "user", "tree_seconds", "tree_steps",
                       "tree_tokens", "tokens_unreported", "tree_chars", "model_failed", "task_flagged"}
    assert details >= {"", "incomplete", "cancelled", "tree_seconds", "tree_steps", "tree_tokens", "tokens_unreported",
                       "tree_chars"}
    assert attempts >= {0, 1, 2}
