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
`request.binding` is its SHA-256. Under a RequestPolicy the document also holds the mode and `write_plan`, the digest of the
request's whole ordered write list, so an approval does not carry over to another list. After a True answer the agent builds
that document again from what is about to run; if it differs, or the tool was replaced, nothing runs. The run is a fresh random
value, so a binding never comes back: an approver that stores a decision under `binding` can not have it replayed on another
call, caller or run.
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
    mode: str = ""                         # these two only under a RequestPolicy
    write_plan: str = ""                   # the digest of the request's whole ordered write list


Approver = Callable[[Any, ApprovalRequest], bool]


@dataclass(frozen=True)
class PlannedWrite:
    """One write of a request, as `RequestPolicy.on_declared` hands it out and `PlannedAgent.resume` may be given it back."""
    child_write_key: str                   # names this write inside its request, the same on every retry
    tool: str
    arguments: Mapping[str, Any]
    after: tuple = ()                      # the keys of the writes it waits for


@dataclass(frozen=True)
class PlanApprovalRequest:
    """What "approve_all_first" asks: one yes for every write that is still to be sent and can go in this run."""
    mode: str
    write_plan: str                        # the digest of the whole ordered list
    writes: tuple                          # ApprovalRequest of each write to be sent, in the order they go
    done: tuple = ()                       # keys of the writes already sent, or seen in place: not sent again
    closed: tuple = ()                     # keys of those that failed: not sent again under this request id
    held: tuple = ()                       # keys of those this run can not send: not asked about, and left unsent


def approval_payload(*, run: str, principal: str, plan_hash: str, step_id: str, step_number: int, goal: str, title: str,
                     tool: str, permission: str, arguments_json: str, paths: Mapping[str, str], mode: str = "",
                     write_plan: str = "") -> str:
    """The canonical document a decision is bound to. `arguments_json` is canonical already, so it appears in it unchanged.
    `paths`: for each path argument, the resolved file the handler will be given."""
    document = {"v": 1, "run": run, "principal": principal, "plan_hash": plan_hash, "step_id": step_id,
                "step_number": step_number, "goal": goal, "title": title, "tool": tool, "permission": permission,
                "arguments": json.loads(arguments_json), "paths": dict(paths)}
    if write_plan:
        document.update(v=2, mode=mode, write_plan=write_plan)
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def binding_of(payload_json: str) -> str:
    return hashlib.sha256(payload_json.encode("ascii")).hexdigest()


__all__ = ["PlanPolicy", "ApprovalRequest", "Approver", "PlannedWrite", "PlanApprovalRequest", "approval_payload", "binding_of"]
