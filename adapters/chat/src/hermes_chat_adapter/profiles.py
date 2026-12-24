"""What differs between the two providers, as data. One converter and one adapter read it.

The values come from each provider's documentation (agent/docs/A6_CHAT_ADAPTER.md, sections 2 and 11). No request has been
sent to either provider, so none of them is confirmed by a live reply.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Profile:
    name: str
    endpoint: str                          # fixed here: no setting or environment variable changes where a key goes
    key_variable: str                      # the name only; the adapter reads no key and no environment variable
    allowed_keys: frozenset                # exactly what a request may hold
    extra: tuple = ()                      # (key, value) sent on every request
    result_name: bool = False              # a tool result also names its tool
    signatures: bool = False               # a reply's tool calls carry a signature that must be sent back
    dropped_keywords: frozenset = frozenset()          # JSON Schema keywords left out of tool parameters


_KEYS = frozenset({"model", "messages", "tools", "max_completion_tokens", "reasoning_effort"})

GROQ = Profile(name="groq", endpoint="https://api.groq.com/openai/v1/chat/completions", key_variable="GROQ_API_KEY",
               allowed_keys=_KEYS | {"include_reasoning"}, extra=(("include_reasoning", False),))

GEMINI = Profile(name="gemini", endpoint="https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                 key_variable="GEMINI_API_KEY", allowed_keys=_KEYS, result_name=True, signatures=True,
                 dropped_keywords=frozenset({"additionalProperties", "maxLength"}))
