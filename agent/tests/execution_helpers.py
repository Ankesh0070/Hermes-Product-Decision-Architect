"""A small application for the execution tests: one read tool (`look`), one write tool (`send`), handlers that play a script."""
from helpers import WRITER

from hermes_agent import Agent, ExecutionPolicy, Limits, PlannedAgent
from hermes_agent.testing import ScriptedApprover, ScriptedModel, say
from secbase.core import events
from secbase.core.tools import Param, Tool, ToolRegistry, ToolRunner

LISTED = frozenset({"look"})


class Flaky:
    """Each call takes the next entry: a value is returned, an exception is raised, a callable is called. The last one repeats."""

    def __init__(self, *script):
        self.script = list(script) or ["fine"]
        self.entered: list = []

    def __call__(self, text):
        self.entered.append(text)
        item = self.script[min(len(self.entered), len(self.script)) - 1]
        if isinstance(item, BaseException):
            raise item
        return item() if callable(item) else item


class Box:
    def __init__(self, *turns, planned=False, approver=None, policy=None, look=None, send=None, execution=None,
                 limits=Limits(max_steps=30), authorize=None, clock=None, per_minute=0, model=None):
        self.look = look or Flaky("found")
        self.send = send or Flaky("sent")
        self.registry = ToolRegistry()
        self.registry.register(Tool("look", "read", {"text": Param("str")}, self.look, per_minute=per_minute))
        self.registry.register(Tool("send", "write", {"text": Param("str")}, self.send, per_minute=per_minute))
        self.sink = events.MemorySink()
        self.model = model or ScriptedModel([say(t) if isinstance(t, str) else t for t in turns])
        limiter = None
        if per_minute:
            from secbase.core.ratelimit import InMemoryRateLimiter
            limiter = InMemoryRateLimiter()
        self.runner = ToolRunner(self.registry, authorize=authorize or (lambda p, perm: perm in p.permissions),
                                 log=events.SecurityLog(self.sink), limiter=limiter)
        kwargs = {"limits": limits, "log": events.SecurityLog(self.sink), "execution": execution or ExecutionPolicy()}
        if clock:
            kwargs["clock"] = clock
        if planned:
            self.approver = approver or ScriptedApprover(True)
            if policy:
                kwargs["policy"] = policy
            self.agent = PlannedAgent(self.model, self.runner, approver=self.approver, **kwargs)
        else:
            self.agent = Agent(self.model, self.runner, **kwargs)

    def run(self, task="Do the task and report.", **kwargs):
        return self.agent.run(WRITER, task, **kwargs)

    def told(self) -> str:
        """Every tool message the model was ever shown."""
        return "\n".join(m.content for _s, transcript, _t in self.model.seen for m in transcript if m.role == "tool")

    def everything(self, result) -> str:
        """Everything that leaves a run: model input, events, trace, records, the result itself."""
        shown = "\n".join([system + "\n".join(m.content for m in transcript) + repr(tools)
                           for system, transcript, tools in self.model.seen])
        return shown + repr([e.as_dict() for e in self.sink.events]) + repr(result)

    def reasons(self) -> list:
        return [e.detail["reason"] for e in self.sink.of_type(events.TOOL_DENIED)]


def states(result) -> list:
    return [(r.tool, r.attempt, r.state) for r in result.call_records]
