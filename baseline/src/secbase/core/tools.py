"""What the model may call, and what it may ask for: one closed allow-list, authorised on the server, validated before use.

A model's request to use a tool is DATA that an attacker may have influenced. So nothing in it is trusted:

  * the tool name must be exactly one of the registered names (no normalising, no prefix matching, no "close enough");
  * the caller's permission is checked from the authenticated principal, never from anything the model or the user wrote,
    and it is checked BEFORE the arguments are parsed or anything runs;
  * arguments are validated against a closed schema: unknown keys refused, types strict, sizes capped. A path argument is
    confined to a root directory, a URL argument to listed hosts; a model can never name an endpoint, a file, a query or a
    policy id of its own choosing;
  * the result is DATA again: redacted, capped, screened, and handed back to the model only inside the untrusted envelope.

`RequestPolicy` is the same idea one level up: the arguments of the call to the model provider itself (no `tools` key unless
the application decided to have tools).

    runner = ToolRunner(registry, authorize=lambda principal, permission: permission in principal.permissions, ...)
    result = runner.run(principal, {"name": "lookup_order", "arguments": {"order_id": 42}}, correlation_id=cid)
"""
import ipaddress
import os
import re
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from ..profile import DEFAULT, Profile
from . import events, redaction, screening
from .ratelimit import RateLimiter


class ToolDenied(Exception):
    """A tool call was refused. `reason` is a fixed word for the security event; the caller of the model never sees it.
    `handler_ran`: True when the handler had been called before the refusal, so it may already have done something."""

    def __init__(self, reason: str):
        self.reason = reason
        self.handler_ran = False
        super().__init__("tool call refused")


# ------------------------------------------------------------------------------------------------ argument kinds
@dataclass(frozen=True)
class Param:
    """One argument. kind: str | int | float | bool | enum | path | url."""
    kind: str
    required: bool = True
    max_len: int = 500                      # str, path, url
    pattern: Optional[str] = None           # str: must fully match
    minimum: Optional[float] = None         # int, float
    maximum: Optional[float] = None
    choices: tuple = ()                     # enum
    root: Optional[str] = None              # path: every value is confined under this directory
    hosts: tuple = ()                       # url: exact host names that may be named
    schemes: tuple = ("https",)             # url


def confine_path(root: str, user_path: Any) -> Path:
    """`user_path` as a path under `root`, or ToolDenied. Refuses absolute paths, drive letters, `..`, NUL bytes, and anything
    that resolves (through symlinks) outside `root`."""
    if not isinstance(user_path, str) or not user_path or len(user_path) > 512 or "\x00" in user_path:
        raise ToolDenied("bad_path")
    if os.path.isabs(user_path) or re.match(r"^[A-Za-z]:", user_path) or user_path.startswith(("\\", "/", "~")):
        raise ToolDenied("absolute_path")
    base = Path(root).resolve()
    target = (base / user_path).resolve()
    if target != base and base not in target.parents:
        raise ToolDenied("path_escape")
    return target


def is_public_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def check_url(value: Any, hosts: tuple, schemes: tuple = ("https",), *, resolver: Optional[Callable] = None) -> str:
    """`value` unchanged if it names an allowed scheme and an allowed host exactly, or ToolDenied. No user info, no IP literals,
    no odd ports. With a `resolver` (socket.getaddrinfo-like) the host must also resolve only to public addresses.

    This checks the NAME. A fetcher must still connect to the address it validated and must not follow redirects on its own
    (a redirect is a new URL that has not been checked): see docs/BASELINE.md."""
    if not isinstance(value, str) or not value or len(value) > 2000 or any(c in value for c in "\x00\r\n\t "):
        raise ToolDenied("bad_url")
    try:
        parts = urllib.parse.urlsplit(value)
        port = parts.port
    except ValueError:
        raise ToolDenied("bad_url") from None
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme.lower() not in schemes or parts.username is not None or parts.password is not None or not host:
        raise ToolDenied("url_not_allowed")
    if port not in (None, 80, 443):
        raise ToolDenied("url_port")
    try:
        ipaddress.ip_address(host)
        raise ToolDenied("url_ip_literal")
    except ValueError:
        pass
    if host not in {h.lower() for h in hosts}:
        raise ToolDenied("url_host")
    if resolver is not None:
        try:
            addresses = {info[4][0] for info in resolver(host, port or 443)}
        except OSError:
            raise ToolDenied("url_unresolvable") from None
        if not addresses or not all(is_public_address(a) for a in addresses):
            raise ToolDenied("url_private_address")
    return value


def _validate(name: str, spec: Param, value: Any) -> Any:
    kind = spec.kind
    if kind in ("str", "path", "url") and not isinstance(value, str):
        raise ToolDenied(f"type:{name}")
    if kind == "str":
        if len(value) > spec.max_len or "\x00" in value:
            raise ToolDenied(f"size:{name}")
        if spec.pattern and not re.fullmatch(spec.pattern, value):
            raise ToolDenied(f"pattern:{name}")
        return value
    if kind in ("int", "float"):
        if isinstance(value, bool) or not isinstance(value, int if kind == "int" else (int, float)):
            raise ToolDenied(f"type:{name}")
        if (spec.minimum is not None and value < spec.minimum) or (spec.maximum is not None and value > spec.maximum):
            raise ToolDenied(f"range:{name}")
        return value
    if kind == "bool":
        if not isinstance(value, bool):
            raise ToolDenied(f"type:{name}")
        return value
    if kind == "enum":
        if not spec.choices:
            raise ToolDenied(f"config:{name}")
        if not any(value == c and type(value) is type(c) for c in spec.choices):        # True is not 1, 1 is not 1.0
            raise ToolDenied(f"choice:{name}")
        return value
    if kind == "path":
        if not spec.root:
            raise ToolDenied(f"config:{name}")
        return confine_path(spec.root, value)
    if kind == "url":
        return check_url(value, spec.hosts, spec.schemes)
    raise ToolDenied(f"config:{name}")


# ------------------------------------------------------------------------------------------------ registry and runner
@dataclass(frozen=True)
class Tool:
    name: str
    permission: str                         # what the PRINCIPAL must be allowed to do (never derived from model text)
    params: Mapping[str, Param]
    handler: Callable[..., Any]
    max_result_chars: int = 8000
    per_minute: int = 30                    # per principal; 0 = unlimited
    with_principal: bool = False            # True: the handler is called handler(principal, **arguments), so it can filter by the CALLER's tenant


class ToolRegistry:
    """The closed set of tools. Empty by default: an application that wants a tool registers it in code."""

    def __init__(self):
        self._tools: dict = {}

    def register(self, tool: Tool) -> Tool:
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,40}", tool.name):
            raise ValueError("tool names are lower-case words with underscores")
        if tool.name in self._tools:
            raise ValueError(f"tool {tool.name!r} is already registered")
        self._tools[tool.name] = tool
        return tool

    def get(self, name: Any) -> Optional[Tool]:
        return self._tools.get(name) if isinstance(name, str) else None

    @property
    def names(self) -> frozenset:
        return frozenset(self._tools)

    def __len__(self) -> int:
        return len(self._tools)


@dataclass(frozen=True)
class ToolResult:
    name: str
    text: str
    trusted: bool = False                   # a tool's output is never trusted: it goes back to the model as data
    flagged: tuple = ()                     # screening categories, if the output looked like an instruction
    withheld: bool = False


class ToolRunner:
    def __init__(self, registry: ToolRegistry, *, authorize: Callable[[Any, str], bool], log: Optional[events.SecurityLog] = None,
                 limiter: Optional[RateLimiter] = None, profile: Profile = DEFAULT, principal_id: Callable[[Any], str] = lambda p: str(getattr(p, "id", p))):
        self.registry, self.authorize, self.log, self.limiter, self.profile = registry, authorize, log, limiter, profile
        self._principal_id = principal_id

    def _deny(self, reason: str, principal, correlation_id: str, tool: Optional[str]) -> ToolDenied:
        if self.log:
            self.log.record(events.TOOL_DENIED, correlation_id=correlation_id, principal_id=self._principal_id(principal) if principal is not None else None,
                            reason=reason, tool=tool if tool in self.registry.names else "(unknown)")
        return ToolDenied(reason)

    def run(self, principal: Any, call: Any, *, correlation_id: str = "") -> ToolResult:
        """Execute one model-requested tool call, or raise ToolDenied. The model never sees why."""
        if not isinstance(call, dict) or set(call) - {"name", "arguments"} or "name" not in call:
            raise self._deny("call_shape", principal, correlation_id, None)
        name, args = call["name"], call.get("arguments", {})
        tool = self.registry.get(name)
        if tool is None:
            raise self._deny("unknown_tool", principal, correlation_id, None)
        if principal is None or not self.authorize(principal, tool.permission):            # BEFORE arguments are looked at
            raise self._deny("not_authorised", principal, correlation_id, name)
        if not isinstance(args, dict):
            raise self._deny("arguments_shape", principal, correlation_id, name)
        if self.limiter is not None and tool.per_minute > 0:
            if not self.limiter.hit(f"tool:{tool.name}:{self._principal_id(principal)}", tool.per_minute, 60.0).allowed:
                raise self._deny("rate_limited", principal, correlation_id, name)
        extra = set(args) - set(tool.params)
        if extra:
            raise self._deny("unknown_argument", principal, correlation_id, name)
        clean: dict = {}
        try:
            for pname, spec in tool.params.items():
                if pname not in args:
                    if spec.required:
                        raise ToolDenied(f"missing:{pname}")
                    continue
                clean[pname] = _validate(pname, spec, args[pname])
        except ToolDenied as err:
            raise self._deny(err.reason, principal, correlation_id, name) from None
        try:
            raw = tool.handler(principal, **clean) if tool.with_principal else tool.handler(**clean)
        except ToolDenied as err:
            raise self._after_handler(err.reason, principal, correlation_id, name) from None
        except Exception:                                  # noqa: BLE001 - the handler's error text is not for the model
            raise self._after_handler("handler_failed", principal, correlation_id, name) from None
        return self._result(tool, raw, principal, correlation_id)

    def _after_handler(self, reason: str, principal, correlation_id: str, tool: str) -> ToolDenied:
        denied = self._deny(reason, principal, correlation_id, tool)
        denied.handler_ran = True
        return denied

    def _result(self, tool: Tool, raw: Any, principal, correlation_id: str) -> ToolResult:
        text = raw if isinstance(raw, str) else repr(raw)
        text = redaction.redact_secrets(text, business_text=True, profile=self.profile)
        if len(text) > tool.max_result_chars:
            text = text[: tool.max_result_chars] + "\n[result cut]"
        found = screening.screen(text, self.profile)
        if found.instruction_like or found.incomplete:
            if self.log:
                self.log.record(events.SUSPICIOUS_INPUT, correlation_id=correlation_id,
                                principal_id=self._principal_id(principal), stage="tool_result", tool=tool.name,
                                categories=sorted(found.categories))
            return ToolResult(tool.name, screening.WITHHELD, False, tuple(sorted(found.categories)), True)
        return ToolResult(tool.name, screening.strip_invisible(text), False, tuple(sorted(found.categories)), False)


# ------------------------------------------------------------------------------------------------ the call to the provider
@dataclass(frozen=True)
class RequestPolicy:
    """Which arguments the application may pass to the model provider. `tools` is not among them unless the application
    decided to have tools and said so here."""
    allowed_keys: frozenset = frozenset({"model", "max_tokens", "system", "messages"})
    forbidden_keys: frozenset = frozenset({"tools", "tool_choice", "mcp_servers", "container", "extra_headers", "extra_body",
                                           "extra_query", "betas", "metadata", "stop_sequences", "service_tier", "functions",
                                           "function_call", "response_format_url"})
    model_pattern: str = r"[A-Za-z0-9][A-Za-z0-9._:\-/]{1,80}"


class RequestPolicyViolation(Exception):
    """Code tried to give the model something it is not allowed to have. A programming error, never caused by a caller."""


def check_model_request(kwargs: dict, policy: RequestPolicy = RequestPolicy()) -> dict:
    """`kwargs` unchanged if it asks for nothing outside the policy; raises RequestPolicyViolation otherwise."""
    extra = set(kwargs) - policy.allowed_keys
    if extra:
        raise RequestPolicyViolation("model request has arguments outside the allow-list: " + ", ".join(sorted(map(str, extra))))
    if not re.fullmatch(policy.model_pattern, str(kwargs.get("model", ""))):
        raise RequestPolicyViolation("model name is not a plain model identifier")
    return kwargs
