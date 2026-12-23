"""Who has to say yes before a planned step runs.

The default is closed: only tools whose permission is in `auto_permissions` run unasked. Everything else must appear in the plan
as one literal call (`fixed_call`), and that literal call is handed to the approver. With no approver, or one that raises, or one
that answers anything but the value True, the step does not run. The approver is only asked about arguments that pass the tool's
declared rules, and text that passes the checks in `unambiguous.py`: by default it also has to be ASCII
(`PlanPolicy.approval_text`). Neither promises that the call will run, or that it reads as what it is:
docs/AGENT_PLANNING.md lists the gaps.

    def approver(principal, request: ApprovalRequest) -> bool: ...

Nothing is remembered: the approver is asked at the moment of the call. What it is asked about is one document,
`request.payload_json` (run, caller, plan, step, goal, title, tool, permission, arguments, resolved paths), and
`request.binding` is its SHA-256. After a True answer the agent builds that document again from what is about to run; if it
differs, or the tool was replaced, nothing runs. The run is a fresh random value, so a binding never comes back: an approver that
stores a decision under `binding` can not have it replayed on another call, caller or run.
"""
import hashlib
import json
from dataclasses import dataclass
from typing import Any, Callable, Mapping

APPROVAL_TEXT = ("ascii", "multilingual")


@dataclass(frozen=True)
class PlanPolicy:
    auto_permissions: frozenset = frozenset({"read"})
    approval_text: str = "ascii"           # "multilingual" is an explicit opt-in: the rules of unambiguous.py still apply

    def __post_init__(self):
        if isinstance(self.auto_permissions, str):
            raise ValueError("auto_permissions is a set of permission names, not one string")
        object.__setattr__(self, "auto_permissions", frozenset(self.auto_permissions))
        if self.approval_text not in APPROVAL_TEXT:
            raise ValueError('approval_text is "ascii" or "multilingual"')

    def needs_approval(self, permission: str) -> bool:
        return permission not in self.auto_permissions


@dataclass(frozen=True)
class ApprovalRequest:
    plan_hash: str
    step_id: str
    step_number: int
    goal: str                              # the plan's goal and title are the model's words: show them as such
    title: str
    tool: str
    permission: str
    arguments: Mapping[str, Any]           # read-only: the values that will be passed to the runner
    arguments_json: str = ""               # the same values as the exact JSON that is decoded to run them, ASCII only: a
                                           # non-ASCII character shows as an escape, which tells it from an ASCII one
    payload_json: str = ""                 # everything the decision is about, as one ASCII document (approval_payload)
    binding: str = ""                      # SHA-256 of payload_json


Approver = Callable[[Any, ApprovalRequest], bool]


def approval_payload(*, run: str, principal: str, plan_hash: str, step_id: str, step_number: int, goal: str, title: str,
                     tool: str, permission: str, arguments_json: str, paths: Mapping[str, str]) -> str:
    """The canonical document a decision is bound to. `arguments_json` is canonical already, so it appears in it unchanged.
    `paths`: for each path argument, the resolved file the handler will be given."""
    document = {"v": 1, "run": run, "principal": principal, "plan_hash": plan_hash, "step_id": step_id,
                "step_number": step_number, "goal": goal, "title": title, "tool": tool, "permission": permission,
                "arguments": json.loads(arguments_json), "paths": dict(paths)}
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def binding_of(payload_json: str) -> str:
    return hashlib.sha256(payload_json.encode("ascii")).hexdigest()


__all__ = ["PlanPolicy", "ApprovalRequest", "Approver", "approval_payload", "binding_of"]
