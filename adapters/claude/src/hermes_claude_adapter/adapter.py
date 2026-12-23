"""`ClaudeModel`: the loop's model callable over a Messages client that the application hands in.

The adapter imports no SDK, reads no key and no environment variable, writes no log and keeps nothing between calls. It does not
retry: the loop does, by its ExecutionPolicy. A client handed in must therefore have its own retries switched off.
"""
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol

from hermes_agent import Turn
from secbase.core.tools import check_model_request

from .convert import KNOWN_STOPS, POLICY, build_request, turn_from
from .errors import ModelCallFailed, classify

EFFORTS = ("low", "medium", "high", "xhigh", "max")
MAX_OUTPUT_TOKENS = 20_000                                   # above this a non-streaming request is not workable


class MessagesClient(Protocol):
    """The only part of a client that is used: `client.messages.create(**request)`, returning an object with `content` (blocks
    with `to_dict()`), `stop_reason`, `model` and `usage`."""
    messages: Any


@dataclass(frozen=True)
class CallInfo:
    """What happened on one call, with no content: no prompt, no reply, no arguments, no error message."""
    model: str
    stop_reason: str                                         # a known value, else "other"; "" when nothing came back
    error_kind: str                                          # "" when the reply was read
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    seconds: float = 0.0


class ClaudeModel:
    """`model(system, transcript, tools) -> Turn`. One instance may serve several threads."""

    def __init__(self, client: MessagesClient, *, model: str, max_tokens: int = 16_000, effort: str = "medium",
                 on_call: Optional[Callable[[CallInfo], None]] = None, clock: Callable[[], float] = time.monotonic):
        if not callable(getattr(getattr(client, "messages", None), "create", None)):
            raise ValueError("the client needs messages.create")
        if not isinstance(model, str):
            raise ValueError("model is a plain model identifier")
        check_model_request({"model": model}, POLICY)        # raises RequestPolicyViolation for an odd name
        if type(max_tokens) is not int or not 1 <= max_tokens <= MAX_OUTPUT_TOKENS:
            raise ValueError(f"max_tokens must be a whole number from 1 to {MAX_OUTPUT_TOKENS}")
        if effort not in EFFORTS:
            raise ValueError("effort must be one of: " + ", ".join(EFFORTS))
        if on_call is not None and not callable(on_call):
            raise ValueError("on_call must be callable")
        self.client, self.model, self.max_tokens, self.effort = client, model, max_tokens, effort
        self.on_call, self.clock = on_call, clock

    def __call__(self, system: str, transcript: tuple, tools: tuple) -> Turn:
        try:
            request = build_request(system, transcript, tools, model=self.model, max_tokens=self.max_tokens, effort=self.effort)
        except ModelCallFailed as err:
            self._report(CallInfo(self.model, "", err.kind))
            raise
        began = self.clock()
        response, kind = None, ""
        try:
            response = self.client.messages.create(**request)
        except Exception as exc:                             # noqa: BLE001 - only its kind goes on
            kind = classify(exc)
        if kind:                                             # raised out here, so the provider's error is not even chained
            self._report(CallInfo(self.model, "", kind, seconds=self._since(began)))
            raise ModelCallFailed(kind)
        stop_reason = getattr(response, "stop_reason", None)
        turn, kind = None, ""
        try:
            turn = turn_from(stop_reason, getattr(response, "content", None))
        except ModelCallFailed as err:
            kind = err.kind
        self._report(self._info(response, stop_reason, kind, self._since(began)))
        if kind:
            raise ModelCallFailed(kind)
        return turn

    def _since(self, began: float) -> float:
        return round(max(0.0, self.clock() - began), 3)

    def _info(self, response: Any, stop_reason: Any, kind: str, seconds: float) -> CallInfo:
        usage = getattr(response, "usage", None)

        def count(name: str) -> int:
            value = getattr(usage, name, 0)
            return value if type(value) is int and value >= 0 else 0

        served = getattr(response, "model", None)
        try:
            check_model_request({"model": served if isinstance(served, str) else ""}, POLICY)
        except Exception:                                    # noqa: BLE001 - not a plain name: not repeated
            served = self.model
        reason = stop_reason if stop_reason in KNOWN_STOPS else "other"
        return CallInfo(served, reason, kind, count("input_tokens"), count("output_tokens"), count("cache_read_input_tokens"),
                        count("cache_creation_input_tokens"), seconds)

    def _report(self, info: CallInfo) -> None:
        if self.on_call is None:
            return
        try:
            self.on_call(info)
        except Exception:                                    # noqa: BLE001 - a broken listener does not change the run
            pass
