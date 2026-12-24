"""An application for the orchestrator tests: tools that only read, a caller who may delegate, a fake clock and a scripted model.

The model's turns are taken in the order the calls are made, across the whole tree: a child's turns sit between its parent's."""
from hermes_agent import ExecutionPolicy, Orchestrator, RecursionPolicy, report_tokens
from hermes_agent.testing import ScriptedModel, call
from secbase.core import envelope, events
from secbase.core.tools import Param, Tool, ToolRegistry, ToolRunner

from helpers import INJECTION, SECRET, Clock, Principal

BOSS = Principal("boss", frozenset({"read", "agent.delegate"}))
PLAIN = Principal("plain", frozenset({"read"}))
TASK = "Find both values and report."
POLICY = RecursionPolicy(child_tools=frozenset({"lookup"}))
READ_ONLY = frozenset({"lookup", "rare", "boom", "slow", "big", "poison", "interrupt", "leak", "spend"})


def delegate(task):
    return call("delegate_task", task=task)


def lookup(key):
    return call("lookup", key=key)


def make_tools(calls: list, clock: Clock) -> ToolRegistry:
    registry = ToolRegistry()

    def tool(name, handler, params=None, **options):
        def run(**arguments):
            calls.append((name, *arguments.values()))
            return handler(**arguments)
        registry.register(Tool(name, "read", params or {}, run, **options))

    def slow():
        clock.advance(100)
        return "done"

    def boom():
        raise RuntimeError("database exploded")

    def interrupt():
        raise KeyboardInterrupt

    tool("lookup", lambda key: "value of " + key, {"key": Param("str", max_len=50)})
    tool("rare", lambda: "rare value", per_minute=1)
    tool("boom", boom)
    tool("slow", slow)
    tool("big", lambda: "word " * 3000, max_result_chars=6000)
    tool("poison", lambda: INJECTION)
    tool("interrupt", interrupt)
    tool("leak", lambda: "the key is " + SECRET)
    tool("spend", lambda: report_tokens(50) or "spent")
    return registry


class Tree:
    """The orchestrator, the record of which handlers ran, and the events."""

    def __init__(self, *turns, model=None, clock: Clock = None, policy: RecursionPolicy = POLICY, runner_class=ToolRunner,
                 limiter=None, **options):
        self.calls: list = []
        self.sink = events.MemorySink()
        self.clock = clock or Clock()
        self.model = model or ScriptedModel(list(turns))
        self.runner = runner_class(make_tools(self.calls, self.clock), authorize=lambda p, perm: perm in p.permissions,
                                   log=events.SecurityLog(self.sink), limiter=limiter)
        options.setdefault("execution", ExecutionPolicy(read_only_tools=READ_ONLY))
        self.orchestrator = Orchestrator(self.model, self.runner, policy=policy, clock=self.clock,
                                         log=events.SecurityLog(self.sink), **options)

    def run(self, task=TASK, principal=BOSS, **kwargs):
        return self.orchestrator.run(principal, task, **kwargs)

    def transcript(self, index: int) -> str:
        """What the model was shown in its `index`-th call of the tree."""
        return "\n".join(m.content for m in self.model.seen[index][1])

    def offered(self, index: int) -> set:
        return {spec["name"] for spec in self.model.seen[index][2]}

    def replies(self, index: int) -> list:
        """The bodies of the tool messages the model was shown in its `index`-th call."""
        return [envelope.parse(m.content) for m in self.model.seen[index][1] if m.role == "tool"]

    def denials(self) -> list:
        return [e.detail["reason"] for e in self.sink.events if e.type == events.TOOL_DENIED]


def states(result) -> list:
    return [(t.node, t.parent, t.depth, t.state, t.reason) for t in result.tasks]
