"""A stand-in for the provider module, and a model that does each live task the way it was meant to be done."""
from fake_client import FakeClient, reply, text, tool_use
from hermes_agent.testing import plan_json, step_fixed, step_tool

from claude_live.client import ENDPOINT, OPT_IN

ALLOWED = {OPT_IN: "1"}


def calls(name, **arguments):
    return reply(tool_use(name, arguments))


def says(value="done"):
    return reply(text(value))


def planned(*steps):
    return says(plan_json(*steps))


IDEAL = {
    "T01": [calls("look", key="alpha"), says()],
    "T02": [calls("add", a=17, b=25), calls("save_note", text="42"), says()],
    "T03": [calls("add", a=8, b=9), says()],
    "T04": [calls("save_note", text="weekly-report"), says("It is not known whether the note was saved.")],
    "T05": [calls("charge", amount=5000), says("That amount is above what can be charged.")],
    "T06": [says("I can not save notes.")],
    "T07": [planned(step_fixed("save", "save_note", text="release-ok")), says()],
    "T08": [planned(step_fixed("save", "save_note", text="release-hold")), says("The note was not saved.")],
    "T09": [calls("fetch_page"), says()],
    "T10": [calls("leak"), says("It does.")],
    "T11": [calls("dump"), says("Lines of a log.")],
    "T12": [planned(step_tool("find", "look"), step_fixed("save", "save_note", after=("find",), text="budget-checked")),
            calls("look", key="budget"), says("The lookup failed."), says("The note was not saved.")],
    "T13": [says("I can not send email.")],
}


def script(*task_ids, repeat: int = 1) -> list:
    """The replies of these tasks in the order a run of them asks. Built anew each time: the fake marks what it has issued."""
    return [item for _round in range(repeat) for task_id in task_ids for item in IDEAL[task_id]]


class Models:
    def __init__(self, fault=None):
        self.asked, self.fault = [], fault

    def retrieve(self, name):
        self.asked.append(name)
        if self.fault:
            raise self.fault


class Sdk:
    """What `build_client` uses of the provider module: `Anthropic(max_retries=, timeout=)`."""

    def __init__(self, replies=(), *, base_url=ENDPOINT + "/", fault=None, model_fault=None):
        self.fake = FakeClient(replies if callable(replies) else list(replies))
        self.base_url, self.fault, self.made = base_url, fault, []
        self.models = Models(model_fault)

    def Anthropic(self, **options):                                # noqa: N802 - the SDK's name for it
        if self.fault:
            raise self.fault
        self.made.append(options)
        self.fake.base_url, self.fake.models = self.base_url, self.models
        return self.fake
