"""Who has to say yes before a planned step runs.

The default is closed: only tools whose permission is in `auto_permissions` run unasked. Everything else must appear in the plan
as one literal call (`fixed_call`), and that exact call is shown to the approver. With no approver, or one that raises, or one
that answers anything but the value True, the step does not run.

    def approver(principal, request: ApprovalRequest) -> bool: ...

Nothing is remembered: the approver is asked at the moment of the call, so an approval can not be carried over to another plan.
An approver that stores decisions should key them on (plan_hash, step_id, tool, arguments).
"""
from dataclasses import dataclass
from typing import Any, Callable, Mapping


@dataclass(frozen=True)
class PlanPolicy:
    auto_permissions: frozenset = frozenset({"read"})

    def __post_init__(self):
        if isinstance(self.auto_permissions, str):
            raise ValueError("auto_permissions is a set of permission names, not one string")
        object.__setattr__(self, "auto_permissions", frozenset(self.auto_permissions))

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
    arguments: Mapping[str, Any]           # read-only: exactly what will run


Approver = Callable[[Any, ApprovalRequest], bool]

__all__ = ["PlanPolicy", "ApprovalRequest", "Approver"]
