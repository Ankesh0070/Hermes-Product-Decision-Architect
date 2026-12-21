"""What the model may be given, and what a request may name: one allow-list each, both closed by default.

Hermes' model has NO tools. It gets a system prompt, one user message and a response schema, and it answers with text that
a person then reviews. Nothing it writes is ever executed, fetched, queried or used as a file name, an endpoint or a
policy identifier. This module is where that is a rule rather than an accident:

  MODEL_TOOL_ALLOWLIST    the tools the model may call. Empty. Adding one is a code change that the tests below make loud.
  check_model_request()   every argument of the call to the model must be one of ALLOWED_REQUEST_KEYS; `tools`, `tool_choice`,
                          `mcp_servers`, extra headers or body fields are refused before the call is made.
  Dispatch table          the HTTP API's allow-list is the default-deny ROUTE_POLICY (hardening/policy.py): a request names a
                          route only by path, and a route with no policy is refused.

What a caller can put in a request is data: free text, numbers and ids that are parsed as integers (`PathId`), and a few
fixed words (`action`, `status`, `kind`) that are checked against a closed set before they reach SQL. No endpoint takes a
tool name, a URL to fetch, a file path or a SQL fragment; tests/test_blackbox_tools.py fails if a new one appears.
"""
import re

MODEL_TOOL_ALLOWLIST: frozenset = frozenset()          # the model may call no tools

ALLOWED_REQUEST_KEYS = frozenset({"model", "max_tokens", "system", "messages", "output_format"})
FORBIDDEN_REQUEST_KEYS = frozenset({"tools", "tool_choice", "mcp_servers", "container", "extra_headers", "extra_body",
                                    "extra_query", "betas", "thinking", "metadata", "stop_sequences", "service_tier"})
_MODEL_NAME = re.compile(r"claude-[a-z0-9][a-z0-9.\-]{1,60}")


class ToolPolicyViolation(Exception):
    """Code tried to give the model something it is not allowed to have. A programming error, never caused by a caller."""


def check_model_request(kwargs: dict) -> dict:
    """Return `kwargs` unchanged if it asks for nothing outside the allow-list; raise ToolPolicyViolation otherwise."""
    extra = set(kwargs) - ALLOWED_REQUEST_KEYS
    if extra:
        raise ToolPolicyViolation("model request has arguments outside the allow-list: " + ", ".join(sorted(extra)))
    if not _MODEL_NAME.fullmatch(str(kwargs.get("model", ""))):
        raise ToolPolicyViolation("model name is not a plain model identifier")
    return kwargs
