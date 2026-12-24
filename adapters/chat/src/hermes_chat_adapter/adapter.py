"""`ChatModel`: the loop's model callable over a chat completions client that the application hands in.

The adapter imports no SDK and opens no connection, reads no key and no environment variable, writes no log and keeps nothing
between calls. It does not retry: the loop does, by its ExecutionPolicy.
"""
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol

from hermes_agent import Turn
from secbase.core.tools import check_model_request

from .convert import build_request, finish_reason, policy, turn_from
from .errors import ModelCallFailed, classify
from .profiles import Profile

EFFORTS = ("low", "medium", "high")                          # what both providers document for every reasoning model
MAX_OUTPUT_TOKENS = 20_000                                   # above this a non-streaming request is not workable


class ChatClient(Protocol):
    """The only part of a client that is used: `client.create(request)`, returning the reply's JSON as a dict. A failed call
    raises; `status_code`, or the class name, says what kind it was."""

    def create(self, request: dict) -> dict: ...


@dataclass(frozen=True)
class CallInfo:
    """What happened on one call, with no content: no prompt, no reply, no arguments, no error message."""
    model: str
    finish_reason: str                                       # a known value, else "other"; "" when nothing came back
    error_kind: str                                          # "" when the reply was read
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    seconds: float = 0.0


class ChatModel:
    """`model(system, transcript, tools) -> Turn`. One instance may serve several threads."""

    def __init__(self, client: ChatClient, *, profile: Profile, model: str, max_tokens: int = 4_000, effort: str = "low",
                 on_call: Optional[Callable[[CallInfo], None]] = None, clock: Callable[[], float] = time.monotonic):
        if not callable(getattr(client, "create", None)):
            raise ValueError("the client needs create(request)")
        if not isinstance(profile, Profile):
            raise ValueError("profile is GROQ or GEMINI")
        if not isinstance(model, str):
            raise ValueError("model is a plain model identifier")
        check_model_request({"model": model}, policy(profile))       # raises RequestPolicyViolation for an odd name
        if type(max_tokens) is not int or not 1 <= max_tokens <= MAX_OUTPUT_TOKENS:
            raise ValueError(f"max_tokens must be a whole number from 1 to {MAX_OUTPUT_TOKENS}")
        if effort not in EFFORTS:
            raise ValueError("effort must be one of: " + ", ".join(EFFORTS))
        if on_call is not None and not callable(on_call):
            raise ValueError("on_call must be callable")
        self.client, self.profile, self.model = client, profile, model
        self.max_tokens, self.effort, self.on_call, self.clock = max_tokens, effort, on_call, clock

    def __call__(self, system: str, transcript: tuple, tools: tuple) -> Turn:
        try:
            request = build_request(system, transcript, tools, profile=self.profile, model=self.model,
                                    max_tokens=self.max_tokens, effort=self.effort)
        except ModelCallFailed as err:
            self._report(CallInfo(self.model, "", err.kind))
            raise
        began = self.clock()
        reply, kind = None, ""
        try:
            reply = self.client.create(request)
        except Exception as exc:                             # noqa: BLE001 - only its kind goes on
            kind = classify(exc)
        if kind:                                             # raised out here, so the provider's error is not even chained
            self._report(CallInfo(self.model, "", kind, seconds=self._since(began)))
            raise ModelCallFailed(kind)
        turn, kind = None, ""
        try:
            turn = turn_from(reply, self.profile)
        except ModelCallFailed as err:
            kind = err.kind
        self._report(self._info(reply, kind, self._since(began)))
        if kind:
            raise ModelCallFailed(kind)
        return turn

    def _since(self, began: float) -> float:
        return round(max(0.0, self.clock() - began), 3)

    def _info(self, reply: Any, kind: str, seconds: float) -> CallInfo:
        def field(source: Any, name: str) -> Any:
            return source.get(name) if isinstance(source, dict) else None

        def count(source: Any, name: str) -> int:
            value = field(source, name)
            return value if type(value) is int and value >= 0 else 0

        usage, served = field(reply, "usage"), field(reply, "model")
        try:
            check_model_request({"model": served if isinstance(served, str) else ""}, policy(self.profile))
        except Exception:                                    # noqa: BLE001 - not a plain name: not repeated
            served = self.model
        return CallInfo(served, finish_reason(reply), kind, count(usage, "prompt_tokens"), count(usage, "completion_tokens"),
                        count(field(usage, "completion_tokens_details"), "reasoning_tokens"), count(usage, "total_tokens"),
                        seconds)

    def _report(self, info: CallInfo) -> None:
        if self.on_call is None:
            return
        try:
            self.on_call(info)
        except Exception:                                    # noqa: BLE001 - a broken listener does not change the run
            pass
