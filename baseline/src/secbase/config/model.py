"""A validated configuration as immutable objects, and the two ways to get one: `parse_config(dict)` and `load_config(path)`.

Nothing here makes a decision about a request. It turns a file into the vocabulary, route table, limits, tool allow-list and
audit settings that `secbase.guard.Guard` hands to the engine.
"""
import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Optional

from ..core.tools import Param
from ..profile import Profile
from . import validate as v

MAX_FILE_BYTES = 256 * 1024
UUID_PATTERN = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"


class ConfigError(ValueError):
    """The configuration is not acceptable. `.issues` lists every problem (path and code; never the offending value)."""

    def __init__(self, issues):
        self.issues = tuple(issues)
        errors = [i for i in self.issues if i.level == "error"]
        head = "; ".join(f"{i.path or '(file)'} {i.code}" for i in errors[:5])
        super().__init__(f"invalid configuration: {len(errors)} error(s): {head}" + (" ..." if len(errors) > 5 else ""))


@dataclass(frozen=True)
class Override:
    id: str
    reason: str
    owner: str
    expires: date


@dataclass(frozen=True)
class Route:
    method: str
    template: str
    access: str
    tenant_scoped: bool = False


@dataclass(frozen=True)
class ToolSpec:
    name: str
    access: str
    params: tuple                 # ((argument name, Param), ...)
    per_minute: int
    max_result_chars: int
    with_principal: bool
    tenant_scoped: bool


@dataclass(frozen=True)
class Limits:
    body_bytes: int
    rate_read_per_min: int
    rate_write_per_min: int
    probe_per_min: int
    auth_failures_per_min: int


@dataclass(frozen=True)
class Config:
    name: str
    kind: str
    level: str
    environment: str
    profile: Profile
    roles: tuple
    tenant_key: Optional[str]
    routes: tuple
    limits: Limits
    tools: tuple
    require_citations: bool
    strict_leaks: bool
    sinks: tuple
    logger: Optional[str]
    target: str
    rate_store: str
    overrides: tuple
    warnings: tuple = field(default=(), compare=False)

    def route_table(self) -> dict:
        """{(METHOD, template): access}: exactly what the HTTP door enforces. A route that is not here is refused."""
        return {(r.method, r.template): r.access for r in self.routes}

    def tool(self, name: str) -> Optional[ToolSpec]:
        return next((t for t in self.tools if t.name == name), None)

    def expired_overrides(self, today: Optional[date] = None) -> tuple:
        today = today or date.today()
        return tuple(o for o in self.overrides if o.expires < today)


def _param(spec: dict) -> Param:
    kind = spec["kind"]
    if kind == "uuid":
        return Param("str", required=spec.get("required", True), max_len=36, pattern=UUID_PATTERN)
    kwargs = {"required": spec.get("required", True)}
    for key in ("max_len", "pattern", "minimum", "maximum", "root"):
        if key in spec:
            kwargs[key] = spec[key]
    for key in ("choices", "hosts", "schemes"):
        if key in spec:
            kwargs[key] = tuple(spec[key])
    return Param(kind, **kwargs)


def _vocabulary(raw: dict) -> Profile:
    kwargs = {}
    for key in v.VOCAB_LISTS:
        if key in raw:
            kwargs[key] = tuple(raw[key])
    if "field_limits" in raw:
        kwargs["field_limits"] = tuple((k, n) for k, n in raw["field_limits"].items())
    if "list_limits" in raw:
        kwargs["list_limits"] = tuple((k, s["items"], s["chars"]) for k, s in raw["list_limits"].items())
    for key in ("default_field_limit", "marker_prefix"):
        if key in raw:
            kwargs[key] = raw[key]
    return Profile(**kwargs)


def parse_config(data, *, today: Optional[date] = None) -> Config:
    issues = v.validate_config(data, today=today)
    if any(i.level == "error" for i in issues):
        raise ConfigError(issues)
    project = data["project"]
    limits = {**v.DEFAULTS["limits"], **data.get("limits", {})}
    rag = {**v.DEFAULTS["rag"], **data.get("rag", {})}
    audit = data.get("audit", {})
    deployment = {**v.DEFAULTS["deployment"], **data.get("deployment", {})}
    tools = []
    for raw in data.get("tools", []):
        tools.append(ToolSpec(
            name=raw["name"], access=raw["access"],
            params=tuple((n, _param(s)) for n, s in raw.get("args", {}).items()),
            per_minute=raw.get("per_minute", v.DEFAULTS["tool"]["per_minute"]),
            max_result_chars=raw.get("max_result_chars", v.DEFAULTS["tool"]["max_result_chars"]),
            with_principal=raw.get("with_principal", False), tenant_scoped=raw.get("tenant_scoped", False)))
    routes = []
    for raw in data.get("routes", []):
        method, template = raw["match"].split(" ", 1)
        routes.append(Route(method, template, raw["access"], raw.get("tenant_scoped", False)))
    return Config(
        name=project["name"], kind=project["kind"], level=project["level"], environment=project.get("environment", "development"),
        profile=_vocabulary(data.get("vocabulary", {})), roles=tuple(data.get("auth", {}).get("roles", ())),
        tenant_key=data.get("auth", {}).get("tenant_key"), routes=tuple(routes), limits=Limits(**limits), tools=tuple(tools),
        require_citations=rag["require_citations"], strict_leaks=rag["strict_leaks"],
        sinks=tuple(audit.get("sinks", v.DEFAULTS["audit"]["sinks"])), logger=audit.get("logger"),
        target=deployment["target"], rate_store=deployment["rate_store"],
        overrides=tuple(Override(o["id"], o["reason"], o["owner"], date.fromisoformat(o["expires"])) for o in data.get("overrides", [])),
        warnings=tuple(i for i in issues if i.level == "warning"))


def _no_duplicate_keys(pairs):
    seen = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError("duplicate key")
        seen[key] = value
    return seen


def _refuse_constant(name):
    raise ValueError("not a JSON number")


def read_json(path) -> object:
    """The file as data, or ConfigError. Refuses large files, duplicate keys (the later one would silently win) and NaN."""
    p = Path(path)
    try:
        if p.stat().st_size > MAX_FILE_BYTES:
            raise ConfigError([v.Issue("error", "", "file_too_large", f"is larger than {MAX_FILE_BYTES // 1024} KiB")])
        raw = p.read_bytes().decode("utf-8-sig")
    except ConfigError:
        raise
    except (OSError, UnicodeDecodeError):
        raise ConfigError([v.Issue("error", "", "unreadable", "cannot be read as a UTF-8 text file")]) from None
    try:
        return json.loads(raw, object_pairs_hook=_no_duplicate_keys, parse_constant=_refuse_constant)
    except json.JSONDecodeError as err:
        raise ConfigError([v.Issue("error", "", "invalid_json", f"line {err.lineno} column {err.colno}: {err.msg}")]) from None
    except ValueError as err:
        raise ConfigError([v.Issue("error", "", "invalid_json", str(err))]) from None
    except RecursionError:
        raise ConfigError([v.Issue("error", "", "invalid_json", "is nested too deeply")]) from None


def load_config(path, *, today: Optional[date] = None) -> Config:
    return parse_config(read_json(path), today=today)
