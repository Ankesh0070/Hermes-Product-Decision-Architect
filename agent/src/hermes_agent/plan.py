"""A plan is DATA the model proposes and the server accepts or refuses.

The model that writes a plan has read the task, and the task may have been written by anyone. So the plan is parsed strictly
(one JSON object, no duplicate keys, no NaN, bounded size and depth), checked against a closed schema, and every tool it names
is checked against the registry and against the caller BEFORE anything runs. A plan can narrow what a run may do; it can not
widen it: the budgets it declares are only ever clamped down, and the risk of a tool comes from the server's own permission
names, never from the plan.

    {"version": 1, "goal": "...", "steps": [
        {"id": "find", "title": "...", "kind": "tool", "tools": ["lookup"], "max_calls": 3},
        {"id": "save", "title": "...", "kind": "fixed_call", "call": {"name": "save_note", "arguments": {"text": "..."}},
         "depends_on": ["find"]},
        {"id": "sum", "title": "...", "kind": "reason", "depends_on": ["find"]}]}

Every refusal is a `PlanError` carrying one fixed code. The code goes to the log and to the caller, never to the model.
"""
import hashlib
import json
import math
import re
from dataclasses import dataclass
from typing import Any, Mapping

from secbase.core import redaction, screening
from secbase.profile import Profile

from .types import Limits

VERSION = 1
KINDS = ("reason", "tool", "fixed_call")
STEP_ID = re.compile(r"[a-z][a-z0-9_]{0,19}")
MAX_GOAL_CHARS = 300
MAX_TITLE_CHARS = 120
MAX_DEPENDENCIES = 4
MAX_STEP_TOOLS = 3
MAX_DEPTH = 6                              # plan, steps, step, call, arguments, and one spare

_KEYS = {"reason": frozenset(), "tool": frozenset({"tools", "max_calls"}), "fixed_call": frozenset({"call"})}
_COMMON = frozenset({"id", "title", "kind", "depends_on"})


class PlanError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__("plan not accepted")


@dataclass(frozen=True)
class PlanStep:
    number: int                            # 1-based position in the plan: what the trace and the events use instead of the id
    id: str
    title: str
    kind: str
    depends_on: tuple = ()
    tools: tuple = ()                      # kind=tool: the only tools callable inside this step
    max_calls: int = 0                     # kind=tool: the step's slice of the tool budget, already clamped
    call_name: str = ""                    # kind=fixed_call
    call_arguments: str = ""               # kind=fixed_call: canonical JSON, so what was approved can not be altered afterwards

    def arguments(self) -> dict:
        """A fresh copy every time: whoever receives it can not change what runs."""
        return json.loads(self.call_arguments) if self.call_arguments else {}


@dataclass(frozen=True)
class Plan:
    goal: str
    steps: tuple                           # as declared
    order: tuple                           # the same steps in the order they run
    hash: str                              # sha256 of the normalised plan


# ------------------------------------------------------------------------------------------------ text -> document
def _too_deep(text: str) -> bool:
    depth, quoted, escaped = 0, False, False
    for ch in text:
        if quoted:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                quoted = False
        elif ch == '"':
            quoted = True
        elif ch in "{[":
            depth += 1
            if depth > MAX_DEPTH:
                return True
        elif ch in "}]":
            depth -= 1
    return False


def _unique_keys(pairs: list) -> dict:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise PlanError("duplicate_key")
    return out


def _no_constant(_name: str):
    raise PlanError("not_json")


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise PlanError("not_json")
    return value


def parse_document(text: Any, max_chars: int) -> Any:
    """The one JSON value in `text`. No code fence, no words around it, no second value."""
    if not isinstance(text, str):
        raise PlanError("not_json")
    if len(text) > max_chars:
        raise PlanError("too_large")
    if _too_deep(text):
        raise PlanError("too_deep")
    try:
        return json.loads(text, object_pairs_hook=_unique_keys, parse_constant=_no_constant, parse_float=_finite)
    except (ValueError, RecursionError):
        raise PlanError("not_json") from None


# ------------------------------------------------------------------------------------------------ document -> plan
def _check(ok: bool, code: str) -> None:
    if not ok:
        raise PlanError(code)


def _text(value: Any, limit: int) -> str:
    _check(isinstance(value, str), "bad_type")
    _check(bool(value.strip()), "bad_shape")
    _check(len(value) <= limit, "too_large")
    return value


def _names(value: Any, most: int, too_many: str) -> tuple:
    _check(isinstance(value, list) and all(isinstance(v, str) for v in value), "bad_type")
    _check(len(value) <= most, too_many)
    _check(len(set(value)) == len(value), "bad_shape")
    return tuple(sorted(value))


def _usable(name: str, tools: Mapping, usable: frozenset) -> None:
    _check(name in tools, "unknown_tool")
    _check(name in usable, "tool_not_authorised")


def _step(raw: Any, number: int, *, tools: Mapping, usable: frozenset, gated: frozenset, limits: Limits) -> PlanStep:
    _check(isinstance(raw, dict), "bad_type")
    kind = raw.get("kind")
    _check(isinstance(kind, str) and kind in KINDS, "bad_shape")
    _check(set(raw) <= _COMMON | _KEYS[kind], "unknown_key")
    _check("id" in raw and "title" in raw, "bad_shape")
    step_id = raw["id"]
    _check(isinstance(step_id, str) and STEP_ID.fullmatch(step_id) is not None, "bad_id")
    title = _text(raw["title"], MAX_TITLE_CHARS)
    depends = _names(raw.get("depends_on", []), MAX_DEPENDENCIES, "too_many_deps")

    if kind == "reason":
        return PlanStep(number, step_id, title, kind, depends)

    if kind == "tool":
        _check("tools" in raw, "bad_shape")
        names = _names(raw["tools"], MAX_STEP_TOOLS, "bad_shape")
        _check(bool(names), "bad_shape")
        for name in names:
            _usable(name, tools, usable)
            _check(name not in gated, "needs_fixed_call")            # a tool that needs approval is only ever a literal call
        declared = raw.get("max_calls", limits.max_step_calls)
        _check(isinstance(declared, int) and not isinstance(declared, bool) and declared >= 1, "bad_budget")
        return PlanStep(number, step_id, title, kind, depends, names, min(declared, limits.max_step_calls))

    call = raw.get("call")
    _check(isinstance(call, dict) and set(call) == {"name", "arguments"}, "bad_call")
    name, arguments = call["name"], call["arguments"]
    _check(isinstance(name, str) and isinstance(arguments, dict), "bad_call")
    _usable(name, tools, usable)
    params = tools[name].params
    _check(set(arguments) <= set(params), "bad_call")
    _check(all(p in arguments for p, spec in params.items() if spec.required), "bad_call")
    _check(all(isinstance(v, (str, int, float, bool)) for v in arguments.values()), "bad_call")
    encoded = json.dumps(arguments, sort_keys=True, separators=(",", ":"), allow_nan=False)
    _check(len(encoded) <= limits.max_argument_chars, "bad_call")    # types and ranges are the runner's job, at execution
    return PlanStep(number, step_id, title, kind, depends, call_name=name, call_arguments=encoded)


def _ordered(steps: tuple) -> tuple:
    """Dependencies first; among the ready steps, the one declared first. Deterministic."""
    ids = {s.id for s in steps}
    for s in steps:
        _check(s.id not in s.depends_on, "self_dependency")
        _check(set(s.depends_on) <= ids, "unknown_dependency")
    done: set = set()
    order: list = []
    while len(order) < len(steps):
        ready = next((s for s in steps if s.id not in done and done.issuperset(s.depends_on)), None)
        _check(ready is not None, "cycle")
        done.add(ready.id)
        order.append(ready)
    return tuple(order)


def _screen(goal: str, steps: tuple, profile: Profile) -> None:
    """Every free-text string of the plan, including the arguments a person may be asked to approve."""
    texts = [goal] + [s.title for s in steps]
    for s in steps:
        texts.extend(v for v in s.arguments().values() if isinstance(v, str))
    for text in texts:
        _check(not redaction.contains_secret(text, business_text=True, profile=profile), "secret_in_plan")
        _check(screening.strip_invisible(text) == text, "text_flagged")      # what is approved must be what is seen
    for text in texts + [" ".join(texts)]:                                   # an instruction split across fields counts too
        found = screening.screen(text, profile)
        _check(not (found.instruction_like or found.incomplete), "text_flagged")


def build_plan(document: Any, *, tools: Mapping, usable: frozenset, gated: frozenset, limits: Limits, profile: Profile) -> Plan:
    """`document` as a Plan, or PlanError. `tools`: the registry by name. `usable`: what THIS caller may use. `gated`: the tools
    that need approval."""
    _check(isinstance(document, dict), "bad_shape")
    _check(set(document) <= {"version", "goal", "steps"}, "unknown_key")
    _check(set(document) == {"version", "goal", "steps"}, "bad_shape")
    _check(type(document["version"]) is int and document["version"] == VERSION, "bad_shape")
    goal = _text(document["goal"], MAX_GOAL_CHARS)
    raw = document["steps"]
    _check(isinstance(raw, list), "bad_type")
    _check(bool(raw), "empty_plan")
    _check(len(raw) <= limits.max_plan_steps, "too_many_steps")
    steps = tuple(_step(s, n, tools=tools, usable=usable, gated=gated, limits=limits) for n, s in enumerate(raw, 1))
    _check(len({s.id for s in steps}) == len(steps), "duplicate_id")
    order = _ordered(steps)
    _screen(goal, steps, profile)
    normal = {"version": VERSION, "goal": goal, "steps": [
        {"id": s.id, "title": s.title, "kind": s.kind, "depends_on": list(s.depends_on), "tools": list(s.tools),
         "max_calls": s.max_calls, "call": [s.call_name, s.call_arguments]} for s in steps]}
    digest = hashlib.sha256(json.dumps(normal, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return Plan(goal, steps, order, digest)


__all__ = ["Plan", "PlanStep", "PlanError", "parse_document", "build_plan", "VERSION"]
