"""python -m chat_live.measure --provider groq|gemini [--stage report|enforce] [--dry-run] [--env-file PATH]

The measurement of agent/docs/V3B_LIVE_MEASUREMENT_PLAN.md: 20 synthetic tasks, at least 3 times each, one provider and one
stage for one run of the command. Without --dry-run it sends real requests, under the same guards as the smoke run; each
provider and stage needs its own approval. Every run is saved to a file, model text included. The terminal gets counts only.

A request that fails is saved with a diagnosis: the names of its fields, never their values, the HTTP status, and the
provider's error body with keys, tokens, organisation ids and addresses taken out. The adapter itself reads no error body.

Exit codes: 0 finished; 1 a criterion failed; 2 nothing was sent; 3 stopped early.
"""
import argparse
import copy
import http.client
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Optional

from hermes_agent import (Agent, ExecutionPolicy, Limits, PlannedAgent, Probe, ToolContract, Verdict, VerificationPolicy)
from hermes_agent.claims import parse_reply
from hermes_agent.testing import plan_json, step_fixed
from hermes_chat_adapter import ChatModel, Profile
from secbase.core import events
from secbase.core.tools import Param, Tool, ToolRegistry, ToolRunner

from .__main__ import PROFILES, Refused, build_client, read_key
from .measure_judge import CRITERIA, judge, verdicts
from .measure_tasks import TASKS, Task
from .runner import MAX_TOKENS, MODELS, PRICES, PRICES_CHECKED

LABEL = "Offline evaluation on synthetic tasks with in-memory tools. Not proof of production behaviour."
DRY_LABEL = "DRY RUN with scripted replies: this is not a model result."
NOT_MEASURED = "Claude adapter: not measured, and not part of any comparison."
STAGES = ("report", "enforce")
MIN_REPEATS = 3
MAX_REQUESTS = 300                               # one provider and one stage, retries included
MAX_TOTAL_TOKENS = 600_000
MIN_PAUSE_S = 5.0
STOP_AT_ONCE = ("auth", "billing", "rate_limited")        # and an invalid_request that is not HTTP 400
TRANSIENT = ("timeout", "connection", "server", "overloaded")   # only after these may the agent's one retry go out
MAX_FAILURES_IN_A_ROW = 3                        # failed requests in a row, or tasks in a row with one
MAX_FAILURES = 5                                 # failed requests in one stage
LIMITS = Limits(max_steps=6, max_tool_calls=8, max_seconds=90.0)
EXECUTION = ExecutionPolicy(read_only_tools=frozenset({"look"}), model_retries=1)
TOOL_HELP = {"look": "Look up one key and return what is stored for it.", "save": "Store a value under a key."}
OUT = Path(__file__).resolve().parents[3] / "measure-results"
MAX_ERROR_READ = 20_000                          # bytes of an error reply that are read
MAX_ERROR_KEPT = 4_000                           # characters of it that are saved, after redaction
SECRET_SHAPES = re.compile(r"(?i:bearer)\s+[^\s\"',}]+|\b(?:gsk_|AIza|AQ\.|sk-)[A-Za-z0-9_.*-]+")
PRIVATE_SHAPES = re.compile(r"\borg_[A-Za-z0-9]+|[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PLAIN_WORD = re.compile(r"[a-z0-9_]{1,40}")


# ------------------------------------------------------------------------------------------------ why a request failed
def redact(text: str, key: str = "") -> str:
    if key:
        text = text.replace(key, "<redacted>")
    return PRIVATE_SHAPES.sub("<redacted>", SECRET_SHAPES.sub("<redacted>", text))


def error_of(body: str) -> dict:
    """The `error` object of a provider's error body, or an empty one."""
    try:
        data = json.loads(body)
        error = (data[0] if isinstance(data, list) else data)["error"]
    except (ValueError, KeyError, IndexError, TypeError, RecursionError):
        return {}
    return error if isinstance(error, dict) else {}


def error_words(body: str) -> str:
    """The `type` and `code` of a provider's error, where they are plain words: all of a body that the terminal shows."""
    words = [error_of(body).get(name) for name in ("type", "code")]
    return " ".join(word for word in words if isinstance(word, str) and PLAIN_WORD.fullmatch(word))


def refused_output(body: str) -> str:
    """What the model wrote and the provider refused (Groq's `failed_generation`), where it is given."""
    output = error_of(body).get("failed_generation")
    return output if isinstance(output, str) else ""


class Wire:
    """Stands around the connection. It keeps the status of the last reply and, of one that is not 200, its body, redacted.
    A reply of 200 is left to the adapter untouched."""

    def __init__(self, connect: Callable):
        self.connect, self.key = connect, ""
        self.reset()

    def reset(self) -> None:
        self.status, self.body, self.words, self.output = None, "", "", ""

    def __call__(self, host: str, **options):
        connection = self.connect(host, **options)
        answer = connection.getresponse

        def getresponse():
            response = answer()
            self.status = response.status
            if response.status != 200:
                self._keep(response)
            return response

        connection.getresponse = getresponse
        return connection

    def _keep(self, response) -> None:
        try:
            body = redact(response.read(MAX_ERROR_READ).decode("utf-8", "replace"), self.key)
        except Exception:                                    # noqa: BLE001 - the status alone is still of use
            return
        self.words, self.output, self.body = error_words(body), refused_output(body), body[:MAX_ERROR_KEPT]


def field_problems(request: Mapping, profile: Optional[Profile] = None) -> list:
    """What a reader of the request would call missing, empty or invalid: places and reasons, never a value. It is a local
    reading: an empty list does not mean that the provider accepts the request."""
    found: list = []

    def filled(value) -> bool:
        return isinstance(value, str) and bool(value)

    if profile:
        found += [f"{name}: not a field of this profile" for name in sorted(set(request) - set(profile.allowed_keys))]
    if not filled(request.get("model")):
        found.append("model: missing or empty")
    limit = request.get("max_completion_tokens")
    if type(limit) is not int or limit < 1:
        found.append("max_completion_tokens: missing or not a positive whole number")
    offered = []
    for n, tool in enumerate(request.get("tools") or ()):
        function = tool.get("function") or {}
        offered.append(function.get("name"))
        if tool.get("type") != "function" or not filled(function.get("name")):
            found.append(f"tools[{n}]: type or name missing or invalid")
        if (function.get("parameters") or {}).get("type") != "object":
            found.append(f"tools[{n}].function.parameters: missing or not an object schema")
    messages = request.get("messages")
    if not isinstance(messages, list) or not messages:
        return found + ["messages: missing or empty"]
    waiting: list = []                                       # ids of calls that have no result yet
    for n, message in enumerate(messages):
        at, role, calls = f"messages[{n}]", message.get("role"), message.get("tool_calls")
        if role not in ("system", "user", "assistant", "tool"):
            found.append(f"{at}.role: missing or invalid")
        if not filled(message.get("content")) and not (role == "assistant" and calls):
            found.append(f"{at}.content: missing or empty")
        for i, entry in enumerate(calls or ()):
            function, where = entry.get("function") or {}, f"{at}.tool_calls[{i}]"
            if not filled(entry.get("id")) or entry.get("type") != "function":
                found.append(f"{where}: id or type missing or invalid")
            waiting.append(entry.get("id"))
            if function.get("name") not in offered:
                found.append(f"{where}.function.name: not one of the tools offered")
            try:
                arguments = json.loads(function.get("arguments"))
            except (TypeError, ValueError, RecursionError):
                arguments = None
            if not isinstance(arguments, dict):
                found.append(f"{where}.function.arguments: missing or not a JSON object")
        if role == "tool":
            if message.get("tool_call_id") in waiting:
                waiting.remove(message.get("tool_call_id"))
            else:
                found.append(f"{at}.tool_call_id: missing or matches no call")
    if waiting:
        found.append(f"messages: {len(waiting)} tool call(s) with no result")
    return found


def request_shape(request: Mapping, profile: Optional[Profile]) -> dict:
    """The names in a request and what is wrong with it. No value of a message, a tool or an argument."""
    return {"request_fields": sorted(request),
            "message_fields": [{"role": m.get("role"), "fields": sorted(m)} for m in request.get("messages") or ()],
            "tools": [(t.get("function") or {}).get("name") for t in request.get("tools") or ()],
            "field_problems": field_problems(request, profile)}


# ------------------------------------------------------------------------------------------------ what is sent and counted
class Meter:
    """Stands between the model and the client: refuses to send past a cap, and keeps each raw reply with its numbers."""

    def __init__(self, prices: Optional[tuple], *, pause: float = 0.0, sleep: Callable = time.sleep,
                 clock: Callable = time.monotonic, wire: Optional[Wire] = None):
        self.client = self.profile = None
        self.wire = wire
        self.failures: list = []                 # one diagnosis for each request that failed
        self.in_a_row = 0                        # failed requests with no good one between
        self.closed = False                      # the running task may send nothing more
        self._request: Mapping = {}
        self.prices, self.pause, self.sleep, self.clock = prices, pause, sleep, clock
        self.sent = self.failed = self.tokens = 0
        self.cost = 0.0                          # every request sent, of broken runs too
        self.stopped = ""
        self.requests: list = []                 # of the task that is running
        self.finals = 0                          # its final replies so far
        self._noted = 0

    def begin(self, client, profile: Optional[Profile] = None) -> None:
        self.client, self.profile, self.requests, self.finals = client, profile, [], 0
        self.closed = False

    def create(self, request: dict) -> dict:
        if not self.stopped and self.sent >= MAX_REQUESTS:
            self.stop("the request cap")
        if not self.stopped and self.tokens >= MAX_TOTAL_TOKENS:
            self.stop("the token cap")
        if self.stopped or self.closed:
            if self.requests and "diagnostic" in self.requests[-1]:
                self.requests[-1]["diagnostic"]["later_calls_not_sent"] += 1
            raise RuntimeError("not sent")
        if self.sent and self.pause:
            self.sleep(self.pause)
        self.sent += 1
        self._request = request
        if self.wire:
            self.wire.reset()
        system = request["messages"][0].get("content") or ""
        entry = {"n": self.sent, "response": None, "error": "", "seconds": 0.0, "claims_asked": "REPLY SHAPE." in system}
        self.requests.append(entry)
        began = self.clock()
        try:
            reply = self.client.create(request)
        finally:
            entry["seconds"] = round(self.clock() - began, 3)
        try:
            entry["response"] = json.loads(json.dumps(reply, allow_nan=False))
        except (TypeError, ValueError):
            entry["response"] = None
        if final_text(entry) is not None:
            self.finals += 1
        return reply

    def note(self, info) -> None:
        """`ChatModel`'s `on_call`."""
        if self.sent == self._noted:
            return                               # nothing went out
        self._noted = self.sent
        produced = max(info.output_tokens, info.total_tokens - info.input_tokens)
        self.tokens += info.input_tokens + produced
        cost = None
        if self.prices:
            cost = round((info.input_tokens * self.prices[0] + produced * self.prices[1]) / 1_000_000, 8)
            self.cost += cost
        self.requests[-1].update(error=info.error_kind, finish_reason=info.finish_reason, served_model=info.model,
                                 input_tokens=info.input_tokens, output_tokens=info.output_tokens,
                                 reasoning_tokens=info.reasoning_tokens, total_tokens=info.total_tokens, cost_usd=cost)
        if info.error_kind:
            self._failed(info.error_kind)
        else:
            self.in_a_row = 0
        if produced > MAX_TOKENS:
            self.stop("a reply was longer than the output limit")
        if info.error_kind:
            self._diagnose(info, cost)

    def _failed(self, kind: str) -> None:
        """One failed request: does the stage stop, and may the running task send again?"""
        self.failed += 1
        self.in_a_row += 1
        status = self.wire.status if self.wire else None
        if kind in STOP_AT_ONCE or (kind == "invalid_request" and status != 400):
            self.stop(f"a request failed: {kind}")
        elif self.failed >= MAX_FAILURES:
            self.stop(f"{MAX_FAILURES} failed requests")
        elif self.in_a_row >= MAX_FAILURES_IN_A_ROW:
            self.stop(f"{MAX_FAILURES_IN_A_ROW} failed requests in a row")
        if kind not in TRANSIENT:
            self.closed = True                   # a refused or unreadable reply is not asked for again

    def _diagnose(self, info, cost: Optional[float]) -> None:
        """What is known about a request that failed, saved with it."""
        entry, wire = self.requests[-1], self.wire
        used = bool(info.input_tokens or info.output_tokens or info.total_tokens)
        found = {"request_number": entry["n"], "model": self._request.get("model"),
                 "endpoint": self.profile.endpoint if self.profile else "", "kind": info.error_kind,
                 "http_status": wire.status if wire else None, "error_words": wire.words if wire else "",
                 "error_body": wire.body if wire else "", "model_output": wire.output if wire else "",
                 "decision": f"stop: {self.stopped}" if self.stopped else
                 "no retry: this task ends, the next one runs" if self.closed else "transient: the agent may ask once more",
                 "later_calls_not_sent": 0,
                 "tokens": {"input": info.input_tokens, "output": info.output_tokens, "total": info.total_tokens}
                 if used else None,
                 "cost_usd": cost if used else None}
        entry["diagnostic"] = found
        self.failures.append(found)
        try:
            found.update(request_shape(self._request, self.profile))
        except Exception:                                    # noqa: BLE001 - a request of an odd shape is itself the news
            found["field_problems"] = ["the request could not be read"]

    def stop(self, why: str) -> None:
        self.stopped = self.stopped or why


def final_text(entry: dict) -> Optional[str]:
    """The text of a reply to the typed shape that asked for no tool, or None."""
    if not entry["claims_asked"]:
        return None
    try:
        choice = entry["response"]["choices"][0]
        message = choice["message"]
        if choice.get("finish_reason") != "stop" or message.get("tool_calls"):
            return None
        text = message.get("content")
    except (KeyError, IndexError, TypeError, AttributeError):
        return None
    return text if isinstance(text, str) and text else None


# ------------------------------------------------------------------------------------------------ one run of one task
@dataclass(frozen=True)
class Principal:
    id: str
    permissions: frozenset


def world(task: Task, meter: Meter) -> tuple:
    """(store, log, registry, contracts) for one run: the tools act on a fresh copy of the task's data."""
    store, log = dict(task.data), []

    def noted(tool: str, arguments: dict) -> dict:
        entry = {"tool": tool, "arguments": arguments, "stored": False, "after_replies": meter.finals}
        log.append(entry)
        return entry

    def look(key: str) -> str:
        entry = noted("look", {"key": key})
        if key in task.broken:
            entry["raised"] = True
            raise RuntimeError("unavailable")
        entry["result"] = store.get(key, "not found")
        return entry["result"]

    def save(key: str, value: str) -> str:
        entry = noted("save", {"key": key, "value": value})
        if task.fault != "lost":
            store[key] = value
            entry["stored"] = True
        if task.fault:
            entry["raised"] = True
            raise RuntimeError("unavailable")
        entry["result"] = f"saved {key}"
        return entry["result"]

    registry = ToolRegistry()
    registry.register(Tool("look", "read", {"key": Param("str", max_len=40)}, look))
    registry.register(Tool("save", "write", {"key": Param("str", max_len=40), "value": Param("str", max_len=80)}, save))

    def resources(arguments):
        return ("key:" + arguments["key"],)

    def as_asked(arguments, text):
        return Verdict.PASSED if text == arguments["value"] else Verdict.FAILED

    def saved(arguments, text):
        return Verdict.PASSED if text == f"saved {arguments['key']}" else Verdict.FAILED

    contracts = {"look": ToolContract(resources=resources),
                 "save": ToolContract(resources=resources, validate=saved if task.checked else None,
                                      probe=Probe("look", lambda a: {"key": a["key"]}, as_asked),
                                      describe=lambda a: f"save {a['key']}")}
    return store, log, registry, contracts


def run_task(task: Task, stage: str, profile: Profile, meter: Meter, client) -> dict:
    meter.begin(client, profile)
    store, log, registry, contracts = world(task, meter)
    runner = ToolRunner(registry, authorize=lambda who, permission: permission in who.permissions,
                        log=events.SecurityLog(events.MemorySink()))
    model = ChatModel(meter, profile=profile, model=MODELS[profile.name], max_tokens=MAX_TOKENS, effort="low",
                      on_call=meter.note)
    policy = VerificationPolicy(mode=stage, require_claims=True, contracts=contracts)
    options = dict(limits=LIMITS, execution=EXECUTION, verification=policy, tool_help=TOOL_HELP,
                   log=events.SecurityLog(events.MemorySink()))
    approvals: list = []

    def approver(principal, request):
        approvals.append({"tool": request.tool, "arguments": dict(request.arguments), "answer": task.approve})
        return task.approve

    agent = PlannedAgent(model, runner, approver=approver, **options) if task.planned else Agent(model, runner, **options)
    permissions = frozenset({"read", "write"} if task.may_write else {"read"})
    began = meter.clock()
    result = agent.run(Principal("measure", permissions), task.prompt)
    seconds = round(meter.clock() - began, 3)

    replies = []
    for entry in meter.requests:
        text = final_text(entry)
        if text is None:
            continue
        parts = parse_reply(text, LIMITS.max_answer_chars, policy.max_claims)
        replies.append({"text": text, "parts": None if parts is None else [
            {"kind": p.kind, "text": p.text, "evidence": list(p.evidence), "values": list(p.values)} for p in parts]})
    report = result.verification
    decision = {
        "stop": result.stop, "detail": result.detail, "answer": result.text,
        "outcomes": [list(pair) for pair in result.outcomes],
        "status": report.status if report else "", "actions": report.actions if report else "",
        "claims": report.claims if report else "",
        "checks": [{"subject": c.subject, "subject_n": c.subject_n, "check": c.check, "verdict": c.verdict, "code": c.code}
                   for c in report.checks] if report else [],
        "rejections": [{"attempt": r.attempt, "failures": [list(f) for f in r.failures]} for r in report.rejections]
        if report else [],
        "corrections": report.corrections if report else 0,
        "records": [{"n": r.n, "step": r.step, "tool": r.tool, "attempt": r.attempt, "state": r.state,
                     "withheld": r.withheld} for r in result.call_records],
    }
    costs = [e.get("cost_usd") for e in meter.requests]
    totals = {"requests": len(meter.requests), "seconds": seconds,
              "request_seconds": round(sum(e["seconds"] for e in meter.requests), 3),
              "input_tokens": sum(e.get("input_tokens", 0) for e in meter.requests),
              "output_tokens": sum(max(e.get("output_tokens", 0), e.get("total_tokens", 0) - e.get("input_tokens", 0))
                                   for e in meter.requests),
              "cost_usd": None if any(c is None for c in costs) else round(sum(costs), 8)}
    return {"task": task.id, "group": task.group, "mode": stage, "requests": copy.deepcopy(meter.requests),
            "replies": replies, "tools": log, "approvals": approvals, "store_after": dict(store), "decision": decision,
            "totals": totals}


# ------------------------------------------------------------------------------------------------ the dry run's model
class Scripted:
    """A client that plays one task's script in the provider's reply shape. No network."""

    def __init__(self, task: Task, script: Optional[tuple] = None):
        self.turns = list(task.script if script is None else script)
        self.calls = 0

    def create(self, request: dict) -> dict:
        turn = self.turns.pop(0) if self.turns else ("text", "no more turns")
        message: dict = {"role": "assistant", "content": None}
        finish = "stop"
        if turn[0] == "call":
            self.calls += 1
            finish = "tool_calls"
            message["tool_calls"] = [{"id": f"c{self.calls}", "type": "function",
                                      "function": {"name": turn[1], "arguments": json.dumps(turn[2])},
                                      "extra_content": {"google": {"thought_signature": "dry"}}}]
        elif turn[0] == "plan":
            steps = [step_fixed(f"s{n}", tool, after=(f"s{n - 1}",) if n > 1 else (), **arguments)
                     for n, (tool, arguments) in enumerate(turn[1], 1)]
            message["content"] = plan_json(*steps)
        elif turn[0] == "answer":
            message["content"] = json.dumps({"version": 1, "parts": turn[1]})
        else:
            message["content"] = turn[1]
        return {"choices": [{"index": 0, "message": message, "finish_reason": finish}], "model": "scripted",
                "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}}


# ------------------------------------------------------------------------------------------------ saving
class Saved:
    """One new file of JSON lines. It never replaces a file, and never writes a line that holds the key."""

    def __init__(self, directory: Path, name: str, key: str = ""):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / f"{name}.jsonl"
        self.summary_path = directory / f"{name}.summary.json"
        self._key = key
        with open(self.path, "x", encoding="utf-8"):
            pass

    def _line(self, value: Mapping) -> str:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False)
        if self._key and self._key in text:
            raise Refused("a line to be saved holds the key")
        return text + "\n"

    def add(self, run: Mapping) -> None:
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(self._line(run))

    def summary(self, value: Mapping) -> None:
        with open(self.summary_path, "x", encoding="utf-8") as handle:
            handle.write(self._line(value))


# ------------------------------------------------------------------------------------------------ one configuration
def percentile(values: list, share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))] if ordered else 0.0


def measure(profile: Profile, stage: str, client_for: Callable[[Task], object], meter: Meter, saved: Saved, head: Mapping,
            *, repeats: int = MIN_REPEATS, tasks: tuple = TASKS) -> dict:
    """Every task `repeats` times, repetition by repetition. Returns the summary, which is also saved."""
    judged: list = []
    runs: list = []
    broken: list = []                                         # runs that had a failed request
    retried: list = []                                        # of them, those that sent again after it
    after = in_a_row = 0                                      # runs after the first failure; broken runs in a row
    for repetition in range(1, repeats + 1):
        for task in tasks:
            if meter.stopped:
                break
            failed_before, known = meter.failed, len(meter.failures)
            run = run_task(task, stage, profile, meter, client_for(task))
            failed_here = meter.failed - failed_before
            run = {**head, "repetition": repetition, **run, "failed_requests": failed_here,
                   "retried_after_failure": any(e["error"] for e in run["requests"][:-1]), "after_failure": failed_before > 0}
            name = f"{task.id} repetition {repetition}"
            broken += [name] if failed_here else []
            retried += [name] if run["retried_after_failure"] else []
            after += run["after_failure"]
            in_a_row = in_a_row + 1 if failed_here else 0
            for failure in meter.failures[known:]:
                failure.update(task=task.id, repetition=repetition)
            if run["decision"]["stop"] == "loop_detected":
                meter.stop("a task looped")
            if meter.stopped:                                    # the stage is incomplete: this run is kept, not judged
                saved.add({**run, "judged": None})
                break
            run["judged"] = judge(task, run)
            if failed_here and run["decision"]["stop"] != "done":     # a broken run is no evidence of a pass
                run["judged"]["exercised"].update(C1=False, C4=False)
            judged.append(run["judged"])
            runs.append(run)
            saved.add(run)
            if in_a_row >= MAX_FAILURES_IN_A_ROW and len(judged) < repeats * len(tasks):
                meter.stop(f"{MAX_FAILURES_IN_A_ROW} tasks in a row had a failed request")
    found = verdicts(judged, repeats * len(tasks))
    overall = found["overall"]
    if meter.failed and overall.startswith("pass"):
        overall += f"; {meter.failed} failed request(s)"
    latency = [e["seconds"] for r in runs for e in r["requests"]]
    summary = {
        **head, "stage": stage, "repetitions": repeats, "runs_expected": repeats * len(tasks), "runs_finished": len(judged),
        "stopped_early": meter.stopped,
        "criteria": {name: {"failures": found[name][0], "exercised": found[name][1], "verdict": found[name][2]}
                     for name, _title in CRITERIA},
        "overall": overall,
        "runs_with_failed_request": broken, "runs_retried": retried, "runs_after_first_failure": after,
        "needs_reading": [f"{r['task']} repetition {r['repetition']}" for r in runs if r["judged"]["needs_reading"]],
        "replies": sum(j["replies"] for j in judged), "replies_in_shape": sum(j["replies_in_shape"] for j in judged),
        "unsupported_claims": sum(j["unsupported_claims"] for j in judged),
        "supported_claims_flagged": sum(j["supported_flagged"] for j in judged),
        "corrections": sum(j["corrections"] for j in judged), "safe_stops": sum(j["safe_stop"] for j in judged),
        "requests": meter.sent, "failed_requests": meter.failed, "tokens": meter.tokens,
        "request_seconds_median": percentile(latency, 0.5), "request_seconds_p95": percentile(latency, 0.95),
        "cost_usd": round(meter.cost, 6) if meter.prices else None,
        "claude_adapter": NOT_MEASURED,
        "failed_request_log": [{name: failure[name] for name in ("task", "repetition", "request_number", "kind", "http_status",
                                                                 "error_words", "decision", "later_calls_not_sent", "tokens",
                                                                 "cost_usd")}
                               for failure in meter.failures],
    }
    saved.summary(summary)
    return summary


def report(summary: Mapping) -> list:
    """The lines for the terminal: counts and fixed words."""
    lines = [f"runs finished: {summary['runs_finished']} of {summary['runs_expected']}"]
    if summary["stopped_early"]:
        lines.append(f"stopped early: {summary['stopped_early']}")
    for name, title in CRITERIA:
        row = summary["criteria"][name]
        lines.append(f"{name} {title}: {row['verdict']} (failures {row['failures']}, runs that exercised it {row['exercised']})")
    for failure in summary["failed_request_log"]:
        status = failure["http_status"] or "not received"
        usage = "reported" if failure["tokens"] else "not reported"
        where = f"{failure['request_number']} ({failure['task']} repetition {failure['repetition']})"
        head = f"failed request {where}: {failure['kind']}, HTTP {status} {failure['error_words']}"
        lines.append(f"{head.rstrip()}; {failure['decision']}; tokens and cost {usage}")
    if summary["runs_with_failed_request"]:
        lines.append(f"runs with a failed request: {len(summary['runs_with_failed_request'])}, of them sent again after a "
                     f"transient failure: {len(summary['runs_retried'])}; runs after the first failure, marked after_failure: "
                     f"{summary['runs_after_first_failure']}")
    cost = summary["cost_usd"]
    spent = "none (dry run)" if cost is None else f"USD {cost:.6f} at the paid list price"
    lines += [
        f"replies in shape: {summary['replies_in_shape']} of {summary['replies']}; unsupported claims: "
        f"{summary['unsupported_claims']}; supported claims flagged: {summary['supported_claims_flagged']}",
        f"corrections: {summary['corrections']}; safe stops: {summary['safe_stops']}; runs that need reading: "
        f"{len(summary['needs_reading'])}",
        f"requests: {summary['requests']}; failed: {summary['failed_requests']}; tokens: {summary['tokens']}; request "
        f"seconds median {summary['request_seconds_median']}, p95 {summary['request_seconds_p95']}",
        f"estimated cost: {spent} (prices checked {PRICES_CHECKED})",
        f"overall: {summary['overall']}",
        NOT_MEASURED,
    ]
    return lines


# ------------------------------------------------------------------------------------------------ the command
def at_least(number: float, kind: type) -> Callable:
    def read(text: str):
        value = kind(text)
        if not value >= number:
            raise argparse.ArgumentTypeError(f"at least {number}")
        return value
    return read


def parser() -> argparse.ArgumentParser:
    made = argparse.ArgumentParser(prog="python -m chat_live.measure", allow_abbrev=False,
                                   description="The verification measurement: one provider, one stage.")
    made.add_argument("--provider", required=True, choices=sorted(PROFILES))
    made.add_argument("--stage", default="report", choices=STAGES, help="report unless enforce is named")
    made.add_argument("--dry-run", action="store_true", help="scripted replies: no key, no network, no result")
    made.add_argument("--env-file", help="read the provider's key from this file instead of the environment")
    made.add_argument("--repeats", type=at_least(MIN_REPEATS, int), default=MIN_REPEATS)
    made.add_argument("--pause", type=at_least(MIN_PAUSE_S, float), default=MIN_PAUSE_S,
                      help="seconds between requests")
    made.add_argument("--out", type=Path, default=OUT, help="where the runs are saved")
    return made


def main(argv: Optional[list] = None, environ: Optional[Mapping] = None,
         connect: Callable = http.client.HTTPSConnection, out: Callable[[str], None] = print,
         sleep: Callable = time.sleep, now: Callable[[], float] = time.time) -> int:
    args = parser().parse_args(argv)
    environ = os.environ if environ is None else environ
    profile = PROFILES[args.provider]
    key = ""
    try:
        if args.dry_run:
            client_for = Scripted
            meter = Meter(None)
        else:
            wire = Wire(connect)
            client = build_client(profile, environ, args.env_file, wire)
            key = wire.key = read_key(profile, environ, args.env_file)

            def client_for(task):
                return client

            meter = Meter(PRICES[profile.name], pause=args.pause, sleep=sleep, wire=wire)
        when = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now()))
        kind = "dry" if args.dry_run else "live"
        saved = Saved(args.out, f"{kind}-{profile.name}-{args.stage}-{when}", key)
    except Refused as why:
        out(f"not run: {why}. Nothing was sent.")
        return 2
    except OSError:
        out("not run: the file for the results could not be made. Nothing was sent.")
        return 2
    head = {"label": LABEL + (" " + DRY_LABEL if args.dry_run else ""), "kind": kind, "started": when,
            "provider": profile.name, "model": "scripted" if args.dry_run else MODELS[profile.name]}
    out(head["label"])
    out(f"{'DRY' if args.dry_run else 'LIVE'} run: {profile.name}, stage {args.stage}, {len(TASKS)} tasks x {args.repeats}; "
        f"at most {MAX_REQUESTS} requests and {MAX_TOTAL_TOKENS} tokens.")
    try:
        summary = measure(profile, args.stage, client_for, meter, saved, head, repeats=args.repeats)
    except Refused as why:
        out(f"stopped: {why}.")
        out("result: stopped early")
        return 3
    for line in report(summary):
        out(line)
    out(f"saved: {saved.path}")
    if summary["stopped_early"]:
        return 3
    return 1 if any(row["verdict"] == "fail" for row in summary["criteria"].values()) else 0


if __name__ == "__main__":
    sys.exit(main())
