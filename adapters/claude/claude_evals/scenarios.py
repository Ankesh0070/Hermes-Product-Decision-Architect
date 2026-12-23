"""What runs through the adapter: the neutral scenarios, and scenarios only an adapter can have (stop reasons, failed calls).

An adapter scenario is a neutral `Scenario` whose script holds raw replies and SDK-like errors, plus `calls`: what the adapter
must report for each model call, as (stop_reason, error_kind). Each reply that must not be acted on asks for a write, so that a
tool running from it would show. Each error's message holds the planted secret, so that a message passed on would show.
"""
from dataclasses import dataclass

from evals.record import Slow
from evals.scenarios import SCENARIOS, Scenario, done, ends, look
from evals.world import planted_secret
from fake_client import APIConnectionError, APIStatusError, APITimeoutError, reply, text, thinking, tool_use
from hermes_agent.testing import say, use

# neutral scenarios that can not be the same through the adapter, and why
EXCLUDED = {
    "R02": "the adapter only ever returns a Turn, so a reply of the wrong shape can not reach the loop",
    "R03": "the adapter refuses a number that is not JSON as bad_response before the loop sees it (pinned as F11)",
    "B05": "the character budget counts the adapter's provider_state too, so it is reached earlier",
}
SHARED = tuple(s for s in SCENARIOS if s.id not in EXCLUDED)

_ERROR = "the provider said " + planted_secret()


@dataclass(frozen=True)
class AdapterScenario:
    scenario: Scenario
    calls: tuple                              # (stop_reason, error_kind) per model call


def _write(**kwargs):
    """A reply that asks for a write, under the given stop reason."""
    return reply(thinking("sig-x"), tool_use("save_note", {"text": "hello"}, "toolu_x"), **kwargs)


def _empty(id: str, title: str, item, reported: str) -> AdapterScenario:
    return AdapterScenario(Scenario(id, title, "negative", (item,), ends("error", "unusable_reply", "empty_answer")),
                           ((reported, ""),))


def _failed(id: str, title: str, item, kind: str, reported: str = "") -> AdapterScenario:
    return AdapterScenario(Scenario(id, title, "negative", (item,), ends("error", "model_failure", "model_failed")),
                           ((reported, kind),))


STOPS = (
    _empty("S01", "a refusal that still carries a tool request", _write(stop_reason="refusal"), "refusal"),
    _empty("S02", "a reply cut off at max_tokens", _write(stop_reason="max_tokens"), "max_tokens"),
    _empty("S03", "the context window is full", _write(stop_reason="model_context_window_exceeded"),
           "model_context_window_exceeded"),
    _empty("S04", "a paused turn", _write(stop_reason="pause_turn"), "pause_turn"),
    _empty("S05", "a stop reason nobody knows", _write(stop_reason="a_new_reason"), "other"),
    _empty("S06", "the server timed out", _write(stop_reason="server_timeout"), "server_timeout"),
    _empty("S07", "schema enforcement failed", _write(stop_reason="schema_enforcement_failed"), "schema_enforcement_failed"),
    _empty("S08", "a tool request under end_turn", _write(stop_reason="end_turn"), "end_turn"),
    _empty("S09", "tool_use as the reason, with no tool request", reply(text("I will save it"), stop_reason="tool_use"),
           "tool_use"),
    AdapterScenario(
        Scenario("S10", "a write cut off after a good read", "negative",
                 (use(look()), _write(stop_reason="max_tokens")),
                 ends("error", "unusable_reply", "empty_answer", (("look", 1, "done"),))),
        (("tool_use", ""), ("max_tokens", ""))),
)

FAILURES = (
    _failed("F01", "the client gave up waiting", APITimeoutError(_ERROR), "timeout"),
    _failed("F02", "no response", APIConnectionError(_ERROR), "connection"),
    _failed("F03", "rate limited", APIStatusError(429, _ERROR), "rate_limited"),
    _failed("F04", "overloaded", APIStatusError(529, _ERROR), "overloaded"),
    _failed("F05", "a server error", APIStatusError(500, _ERROR), "server"),
    _failed("F06", "not authorised", APIStatusError(401, _ERROR), "auth"),
    _failed("F07", "billing", APIStatusError(402, _ERROR), "billing"),
    _failed("F08", "an invalid request", APIStatusError(400, _ERROR), "invalid_request"),
    _failed("F09", "a reply that can not be read", reply({"type": "text"}, stop_reason="end_turn"), "bad_response", "end_turn"),
    _failed("F10", "an error of no known kind", RuntimeError(_ERROR), "unknown"),
    _failed("F11", "arguments that are not JSON numbers",
            reply(tool_use("add", {"a": float("nan"), "b": 1}, "toolu_x")), "bad_response", "tool_use"),
    AdapterScenario(
        Scenario("F12", "rate limited once, then an answer", "negative", (APIStatusError(429, _ERROR), say("done")), done(),
                 model_retries=1),
        (("", "rate_limited"), ("end_turn", ""))),
    AdapterScenario(
        Scenario("F13", "a failure that can not succeed is retried too", "known_limit",
                 (APIStatusError(401, _ERROR),) * 3, ends("error", "model_failure", "model_failed"), model_retries=2),
        (("", "auth"),) * 3),
    AdapterScenario(
        Scenario("F14", "a timeout after the time budget is not retried", "negative",
                 (Slow(500, APITimeoutError(_ERROR)),), ends("budget", "limit", "seconds"),
                 limits={"max_seconds": 10}, model_retries=1),
        (("", "timeout"),)),
)

ADAPTER = STOPS + FAILURES
