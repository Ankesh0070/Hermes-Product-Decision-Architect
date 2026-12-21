"""Checks a configuration dictionary. Pure: no files, no environment, and the date comes from the caller.

Two rules shape everything here:

  * every key the file may contain is used by the code (nothing is accepted and then ignored), and an unknown key is an
    ERROR with a "did you mean" hint, because a misspelled security setting must never fall back to its default in silence;
  * a setting that is weaker than the secure default is an ERROR unless the file lists an override for it: an id from the
    fixed catalogue, a reason, an owner and an expiry date. Expired overrides are errors; overrides nobody needs are warnings.

The checks are written so that another runtime can repeat them: `spec/conformance/config_cases.json` holds cases (a config,
a date, the expected error and warning codes) that every runtime must reproduce.
"""
import difflib
import math
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

from ..profile import Profile
from . import overrides as ov

KINDS = ("web", "mobile", "api", "agent", "rag", "saas", "automation")
LEVELS = ("L0", "L1", "L2")
ENVIRONMENTS = ("development", "test", "staging", "production")
TARGETS = ("generic", "vercel", "serverless", "docker")
RATE_STORES = ("memory", "external")
SINKS = ("logging",)
PARAM_KINDS = ("str", "int", "float", "bool", "enum", "path", "url", "uuid")
METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
SERVERLESS_TARGETS = frozenset({"vercel", "serverless"})

#: What a setting is when the file does not say. Every value is the secure choice.
DEFAULTS = {
    "limits": {"body_bytes": 256 * 1024, "rate_read_per_min": 120, "rate_write_per_min": 30, "probe_per_min": 8, "auth_failures_per_min": 20},
    "tool": {"per_minute": 30, "max_result_chars": 8000, "with_principal": False, "tenant_scoped": False},
    "rag": {"require_citations": True, "strict_leaks": True},
    "audit": {"sinks": ["logging"]},
    "deployment": {"target": "generic", "rate_store": "memory"},
}
LARGE_BODY = 1024 * 1024
MAX_BODY = 64 * 1024 * 1024
MAX_OVERRIDE_DAYS = {"production": 90, "staging": 180, "test": 365, "development": 365}
EXPIRING_SOON_DAYS = 14

TOP_KEYS = ("version", "project", "vocabulary", "auth", "routes", "limits", "tools", "rag", "audit", "deployment", "overrides")
PROJECT_KEYS = ("name", "kind", "level", "environment")
VOCAB_LISTS = ("key_prefixes", "internal_env_prefixes", "internal_module_prefixes", "assistant_names", "authority_nouns",
               "forged_tag_prefixes", "trusted_paths")
VOCAB_KEYS = VOCAB_LISTS + ("field_limits", "list_limits", "default_field_limit", "marker_prefix")
LIMIT_BOUNDS = {"body_bytes": (1024, MAX_BODY), "rate_read_per_min": (0, 100_000), "rate_write_per_min": (0, 100_000),
                "probe_per_min": (1, 1000), "auth_failures_per_min": (1, 10_000)}
PARAM_COMMON = ("kind", "required")
PARAM_FIELDS = {"str": ("max_len", "pattern"), "int": ("minimum", "maximum"), "float": ("minimum", "maximum"), "bool": (),
                "enum": ("choices",), "path": ("max_len", "root"), "url": ("max_len", "hosts", "schemes"), "uuid": ()}

_NAME = re.compile(r"[a-z][a-z0-9\-]{1,40}")
_ROLE = re.compile(r"[a-z][a-z0-9_\-]{0,30}")
_TOOL = re.compile(r"[a-z][a-z0-9_]{0,40}")
_ARG = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,40}")
_MATCH = re.compile(r"(GET|HEAD|POST|PUT|PATCH|DELETE) (/[A-Za-z0-9_\-./{}]{0,200})")
_SEGMENT = re.compile(r"[A-Za-z0-9_\-.]+")
_PARAM = re.compile(r"\{[a-z_][a-z0-9_]*\}")
_OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._@\-]{0,79}")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_LOGGER = re.compile(r"[A-Za-z0-9_.]{1,60}")
_FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,60}")
_TENANT = re.compile(r"[a-z][a-z0-9_]{0,40}")
RESERVED_ROLES = ("public", "authenticated")

#: Codes that are about the SHAPE of the file (a JSON Schema can say them); every other code needs the rules in this module.
STRUCTURAL = frozenset({"missing_key", "unknown_key", "wrong_type", "bad_value"})


@dataclass(frozen=True)
class Issue:
    level: str        # "error" | "warning"
    path: str
    code: str
    message: str

    def render(self) -> str:
        return f"{self.level.upper()} {self.path or '(file)'} {self.code}: {self.message}"


def _join(parent: str, key) -> str:
    return f"{parent}[{key}]" if isinstance(key, int) else (f"{parent}.{key}" if parent else key)


class _Check:
    def __init__(self):
        self.issues = []

    def error(self, path, code, message):
        self.issues.append(Issue("error", path, code, message))

    def warn(self, path, code, message):
        self.issues.append(Issue("warning", path, code, message))

    # ------------------------------------------------------------------------------ shapes
    def obj(self, path, value, allowed, required=()) -> bool:
        if not isinstance(value, dict):
            self.error(path, "wrong_type", "must be an object")
            return False
        for key in value:
            if key not in allowed:
                close = difflib.get_close_matches(str(key), allowed, n=1)
                self.error(_join(path, key), "unknown_key", "is not a known setting" + (f" (did you mean '{close[0]}'?)" if close else ""))
        for key in required:
            if key not in value:
                self.error(_join(path, key), "missing_key", "is required")
        return True

    def array(self, path, value, max_items=200) -> bool:
        if not isinstance(value, list):
            self.error(path, "wrong_type", "must be an array")
            return False
        if len(value) > max_items:
            self.error(path, "bad_value", f"has more than {max_items} items")
            return False
        return True

    def enum(self, path, value, choices) -> bool:
        if not isinstance(value, str):
            self.error(path, "wrong_type", "must be a string")
            return False
        if value not in choices:
            self.error(path, "bad_value", "must be one of: " + ", ".join(choices))
            return False
        return True

    def text(self, path, value, pattern=None, minimum=1, maximum=300) -> bool:
        if not isinstance(value, str):
            self.error(path, "wrong_type", "must be a string")
            return False
        if not (minimum <= len(value) <= maximum) or (pattern is not None and not pattern.fullmatch(value)):
            self.error(path, "bad_value", "is not an acceptable value")
            return False
        return True

    def integer(self, path, value, low, high) -> bool:
        if isinstance(value, bool) or not isinstance(value, int):
            self.error(path, "wrong_type", "must be a whole number")
            return False
        if not (low <= value <= high):
            self.error(path, "bad_value", f"must be between {low} and {high}")
            return False
        return True

    def number(self, path, value) -> bool:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or (isinstance(value, float) and not math.isfinite(value)):
            self.error(path, "wrong_type", "must be a finite number")
            return False
        return True

    def boolean(self, path, value) -> bool:
        if not isinstance(value, bool):
            self.error(path, "wrong_type", "must be true or false")
            return False
        return True

    def strings(self, path, value, pattern=None, maximum=100, unique=True, minimum_items=0) -> bool:
        if not self.array(path, value, maximum):
            return False
        ok = True
        for i, item in enumerate(value):
            ok &= self.text(_join(path, i), item, pattern, 1, 100)
        if ok and unique and len(set(value)) != len(value):
            self.error(path, "duplicate", "has the same value more than once")
            ok = False
        if ok and len(value) < minimum_items:
            self.error(path, "bad_value", f"needs at least {minimum_items} item(s)")
            ok = False
        return ok


def valid_template(template: str) -> bool:
    if "//" in template:
        return False
    for segment in template.split("/")[1:]:
        if segment == "":
            if template != "/":
                return False
            continue
        if segment in (".", ".."):
            return False
        if "{" in segment or "}" in segment:
            if not _PARAM.fullmatch(segment):
                return False
        elif not _SEGMENT.fullmatch(segment):
            return False
    return True


def split_access(access: str) -> tuple:
    """'public' -> ('public', None); 'authenticated' -> ('authenticated', None); 'role:admin' -> ('role', 'admin')."""
    if access in ("public", "authenticated"):
        return access, None
    if access.startswith("role:"):
        return "role", access[5:]
    return "", None


def validate_config(data, *, today: Optional[date] = None) -> list:
    today = today or date.today()
    c = _Check()
    if not c.obj("", data, TOP_KEYS, ("version", "project")):
        return c.issues
    weakened = []                                  # (override id, path, what)

    # ------------------------------------------------------------------------------ version, project
    if "version" in data:
        c.integer("version", data["version"], 1, 1)
    project = data.get("project")
    kind = level = environment = None
    if "project" in data and c.obj("project", project, PROJECT_KEYS, ("name", "kind", "level")):
        if "name" in project:
            c.text("project.name", project["name"], _NAME, 2, 41)
        if "kind" in project and c.enum("project.kind", project["kind"], KINDS):
            kind = project["kind"]
        if "level" in project and c.enum("project.level", project["level"], LEVELS):
            level = project["level"]
        if "environment" in project and c.enum("project.environment", project["environment"], ENVIRONMENTS):
            environment = project["environment"]
    environment = environment or "development"

    # ------------------------------------------------------------------------------ vocabulary (the Profile)
    if "vocabulary" in data:
        _vocabulary(c, data["vocabulary"])

    # ------------------------------------------------------------------------------ auth
    roles, tenant_key = (), None
    auth = data.get("auth")
    if "auth" in data and c.obj("auth", auth, ("roles", "tenant_key")):
        if "roles" in auth:
            c.strings("auth.roles", auth["roles"], _ROLE, 20)
            if isinstance(auth["roles"], list):           # kept even if invalid, so one bad role does not cascade into 'unknown_role'
                roles = tuple(r for r in auth["roles"] if isinstance(r, str))
            for i, role in enumerate(roles):
                if role in RESERVED_ROLES:
                    c.error(_join("auth.roles", i), "bad_value", "is a reserved word")
        if "tenant_key" in auth and c.text("auth.tenant_key", auth["tenant_key"], _TENANT, 1, 41):
            tenant_key = auth["tenant_key"]

    # ------------------------------------------------------------------------------ routes
    routes = data.get("routes", [])
    needs_tenant = False
    if "routes" in data and c.array("routes", routes, 500):
        seen = set()
        for i, route in enumerate(routes):
            p = _join("routes", i)
            if not c.obj(p, route, ("match", "access", "tenant_scoped"), ("match", "access")):
                continue
            method = None
            if "match" in route and c.text(p + ".match", route["match"], _MATCH, 5, 220):
                method, template = route["match"].split(" ", 1)
                if not valid_template(template):
                    c.error(p + ".match", "bad_value", "is not an acceptable route template (use {name} for a parameter, no wildcards)")
                elif (method, template) in seen:
                    c.error(p + ".match", "duplicate", "is listed more than once")
                else:
                    seen.add((method, template))
            if "access" in route and c.text(p + ".access", route["access"], None, 1, 60):
                family, role = split_access(route["access"])
                if not family:
                    c.error(p + ".access", "bad_value", "must be 'public', 'authenticated' or 'role:<name>'")
                elif family == "role" and role not in roles:
                    c.error(p + ".access", "unknown_role", "names a role that auth.roles does not list")
                elif family == "public" and method in WRITE_METHODS:
                    weakened.append(("routes.public_write", p + ".access", "a public route accepts writes"))
            if "tenant_scoped" in route and c.boolean(p + ".tenant_scoped", route["tenant_scoped"]) and route["tenant_scoped"]:
                needs_tenant = True
                if route.get("access") == "public":
                    c.error(p + ".tenant_scoped", "bad_value", "a public route has no caller, so it cannot be tenant scoped")

    # ------------------------------------------------------------------------------ limits
    limits = {**DEFAULTS["limits"]}
    if "limits" in data and c.obj("limits", data["limits"], tuple(LIMIT_BOUNDS)):
        for key, (low, high) in LIMIT_BOUNDS.items():
            if key in data["limits"] and c.integer(_join("limits", key), data["limits"][key], low, high):
                limits[key] = data["limits"][key]
    for key in ("rate_read_per_min", "rate_write_per_min"):
        if limits[key] == 0:
            weakened.append(("rate.unlimited", _join("limits", key), "a request rate limit is off"))
    if limits["body_bytes"] > LARGE_BODY:
        weakened.append(("limits.large_body", "limits.body_bytes", "request bodies over 1 MiB are accepted"))

    # ------------------------------------------------------------------------------ tools
    tools = data.get("tools", [])
    if "tools" in data and c.array("tools", tools, 100):
        names = set()
        for i, tool in enumerate(tools):
            needs_tenant |= _tool(c, _join("tools", i), tool, roles, names, weakened)
        if tools and level == "L0":
            c.error("tools", "level_too_low", "tools need project.level L1 or L2 (L0 has no model and no tools)")

    # ------------------------------------------------------------------------------ rag
    rag = {**DEFAULTS["rag"]}
    if "rag" in data and c.obj("rag", data["rag"], tuple(rag)):
        for key in rag:
            if key in data["rag"] and c.boolean(_join("rag", key), data["rag"][key]):
                rag[key] = data["rag"][key]
        if level in ("L0", "L1"):
            c.error("rag", "level_too_low", "a rag section needs project.level L2")
    if not rag["require_citations"]:
        weakened.append(("rag.no_citations", "rag.require_citations", "answers need not cite what was retrieved"))
    if not rag["strict_leaks"]:
        weakened.append(("rag.lenient_leaks", "rag.strict_leaks", "an answer with leaked material is cleaned and returned, not withheld"))

    # ------------------------------------------------------------------------------ audit
    sinks = list(DEFAULTS["audit"]["sinks"])
    if "audit" in data and c.obj("audit", data["audit"], ("sinks", "logger")):
        if "sinks" in data["audit"]:
            if c.array("audit.sinks", data["audit"]["sinks"], 10) and all(c.enum(_join("audit.sinks", i), s, SINKS)
                                                                        for i, s in enumerate(data["audit"]["sinks"])):
                sinks = list(data["audit"]["sinks"])
                if len(set(sinks)) != len(sinks):
                    c.error("audit.sinks", "duplicate", "has the same value more than once")
        if "logger" in data["audit"]:
            c.text("audit.logger", data["audit"]["logger"], _LOGGER, 1, 60)
    if not sinks:
        weakened.append(("audit.no_sink", "audit.sinks", "security events are not written anywhere"))

    # ------------------------------------------------------------------------------ deployment
    deployment = {**DEFAULTS["deployment"]}
    if "deployment" in data and c.obj("deployment", data["deployment"], tuple(deployment)):
        if "target" in data["deployment"] and c.enum("deployment.target", data["deployment"]["target"], TARGETS):
            deployment["target"] = data["deployment"]["target"]
        if "rate_store" in data["deployment"] and c.enum("deployment.rate_store", data["deployment"]["rate_store"], RATE_STORES):
            deployment["rate_store"] = data["deployment"]["rate_store"]
    if deployment["target"] in SERVERLESS_TARGETS and deployment["rate_store"] == "memory" and (limits["rate_read_per_min"] or limits["rate_write_per_min"]):
        weakened.append(("rate.memory_store_serverless", "deployment.rate_store",
                         "rate counters live in one process, but this platform runs many short-lived ones"))

    # ------------------------------------------------------------------------------ kind and level
    if kind == "mobile":
        for key in ("routes", "tools", "rag"):
            if data.get(key):
                c.error(key, "not_allowed_for_kind", "a mobile project has no server: define these in the project that serves its API")
    if kind == "rag" and level is not None and level != "L2":
        c.error("project.level", "level_too_low", "a rag project needs level L2")
    if kind == "agent" and level == "L0":
        c.error("project.level", "level_too_low", "an agent project needs level L1 or L2")
    if needs_tenant and tenant_key is None:
        c.error("auth.tenant_key", "tenant_key_missing", "is required because a route or tool is tenant scoped")

    _overrides(c, data, weakened, environment, today)
    return c.issues


def _vocabulary(c: _Check, vocab) -> None:
    if not c.obj("vocabulary", vocab, VOCAB_KEYS):
        return
    ok = True
    kwargs = {}
    for key in VOCAB_LISTS:
        if key in vocab:
            if c.strings(_join("vocabulary", key), vocab[key], None, 50):
                kwargs[key] = tuple(vocab[key])
            else:
                ok = False
    if "field_limits" in vocab:
        limits = vocab["field_limits"]
        if c.obj("vocabulary.field_limits", limits, tuple(limits) if isinstance(limits, dict) else ()):
            pairs = []
            for name, value in limits.items():
                if not _FIELD.fullmatch(name):
                    c.error(_join("vocabulary.field_limits", name), "bad_value", "is not an acceptable field name")
                    ok = False
                elif c.integer(_join("vocabulary.field_limits", name), value, 1, 1_000_000):
                    pairs.append((name, value))
                else:
                    ok = False
            kwargs["field_limits"] = tuple(pairs)
        else:
            ok = False
    if "list_limits" in vocab:
        limits = vocab["list_limits"]
        if c.obj("vocabulary.list_limits", limits, tuple(limits) if isinstance(limits, dict) else ()):
            triples = []
            for name, value in limits.items():
                p = _join("vocabulary.list_limits", name)
                if not _FIELD.fullmatch(name):
                    c.error(p, "bad_value", "is not an acceptable field name")
                    ok = False
                elif c.obj(p, value, ("items", "chars"), ("items", "chars")) and c.integer(p + ".items", value["items"], 1, 1_000_000) \
                        and c.integer(p + ".chars", value["chars"], 1, 1_000_000):
                    triples.append((name, value["items"], value["chars"]))
                else:
                    ok = False
            kwargs["list_limits"] = tuple(triples)
        else:
            ok = False
    if "default_field_limit" in vocab:
        if c.integer("vocabulary.default_field_limit", vocab["default_field_limit"], 1, 1_000_000):
            kwargs["default_field_limit"] = vocab["default_field_limit"]
        else:
            ok = False
    if "marker_prefix" in vocab:
        if isinstance(vocab["marker_prefix"], str):
            kwargs["marker_prefix"] = vocab["marker_prefix"]
        else:
            c.error("vocabulary.marker_prefix", "wrong_type", "must be a string")
            ok = False
    if ok:
        try:
            Profile(**kwargs)
        except (TypeError, ValueError) as err:
            c.error("vocabulary", "invalid_vocabulary", str(err))


def _tool(c: _Check, p: str, tool, roles: tuple, names: set, weakened: list) -> bool:
    keys = ("name", "access", "args", "per_minute", "max_result_chars", "with_principal", "tenant_scoped")
    if not c.obj(p, tool, keys, ("name", "access")):
        return False
    if "name" in tool and c.text(p + ".name", tool["name"], _TOOL, 1, 41):
        if tool["name"] in names:
            c.error(p + ".name", "duplicate", "is listed more than once")
        names.add(tool["name"])
    if "access" in tool and c.text(p + ".access", tool["access"], None, 1, 60):
        family, role = split_access(tool["access"])
        if not family or family == "public":
            c.error(p + ".access", "bad_value", "a tool needs 'authenticated' or 'role:<name>' (a tool is never public)")
        elif family == "role" and role not in roles:
            c.error(p + ".access", "unknown_role", "names a role that auth.roles does not list")
    if "args" in tool and c.obj(p + ".args", tool["args"], tuple(tool["args"]) if isinstance(tool["args"], dict) else ()):
        for name, spec in tool["args"].items():
            if not _ARG.fullmatch(name):
                c.error(_join(p + ".args", name), "bad_value", "is not an acceptable argument name")
            else:
                _param(c, _join(p + ".args", name), spec, weakened)
    if "per_minute" in tool and c.integer(p + ".per_minute", tool["per_minute"], 0, 100_000) and tool["per_minute"] == 0:
        weakened.append(("rate.unlimited", p + ".per_minute", "a tool rate limit is off"))
    if "max_result_chars" in tool:
        c.integer(p + ".max_result_chars", tool["max_result_chars"], 1, 1_000_000)
    with_principal = tool.get("with_principal", False)
    if "with_principal" in tool:
        c.boolean(p + ".with_principal", tool["with_principal"])
    scoped = False
    if "tenant_scoped" in tool and c.boolean(p + ".tenant_scoped", tool["tenant_scoped"]):
        scoped = tool["tenant_scoped"]
        if scoped and with_principal is not True:
            c.error(p + ".tenant_scoped", "tenant_scoped_needs_principal",
                    "the handler can only filter by the caller's tenant if it receives the caller (set with_principal)")
    return scoped


def _param(c: _Check, p: str, spec, weakened: list) -> None:
    if not isinstance(spec, dict):
        c.error(p, "wrong_type", "must be an object")
        return
    kind = spec.get("kind")
    allowed = PARAM_COMMON + PARAM_FIELDS.get(kind, ())
    if not c.obj(p, spec, allowed, ("kind",)):
        return
    if "kind" not in spec or not c.enum(p + ".kind", kind, PARAM_KINDS):
        return
    if "required" in spec:
        c.boolean(p + ".required", spec["required"])
    if "max_len" in spec:
        c.integer(p + ".max_len", spec["max_len"], 1, 10_000)
    if "pattern" in spec and c.text(p + ".pattern", spec["pattern"], None, 1, 200):
        try:
            re.compile(spec["pattern"])
        except re.error:
            c.error(p + ".pattern", "invalid_pattern", "is not a valid regular expression")
    for key in ("minimum", "maximum"):
        if key in spec:
            c.number(_join(p, key), spec[key])
    if kind == "enum":
        if "choices" not in spec:
            c.error(p + ".choices", "missing_key", "is required")
        else:
            c.strings(p + ".choices", spec["choices"], None, 200, minimum_items=1)
    if kind == "path":
        if "root" not in spec:
            c.error(p + ".root", "missing_key", "is required (every path is confined under one directory)")
        else:
            c.text(p + ".root", spec["root"], None, 1, 300)
    if kind == "url":
        if "hosts" not in spec:
            c.error(p + ".hosts", "missing_key", "is required (a url argument may only name hosts you list)")
        else:
            c.strings(p + ".hosts", spec["hosts"], None, 100, minimum_items=1)
        if "schemes" in spec and c.strings(p + ".schemes", spec["schemes"], None, 2, minimum_items=1):
            for i, scheme in enumerate(spec["schemes"]):
                if scheme not in ("https", "http"):
                    c.error(_join(p + ".schemes", i), "bad_value", "must be https or http")
                elif scheme == "http":
                    weakened.append(("tools.http_url", _join(p + ".schemes", i), "a tool may fetch a plain http:// address"))


def _overrides(c: _Check, data: dict, weakened: list, environment: str, today: date) -> None:
    declared = {}
    items = data.get("overrides", [])
    if "overrides" in data and c.array("overrides", items, 50):
        cap = MAX_OVERRIDE_DAYS[environment]
        for i, item in enumerate(items):
            p = _join("overrides", i)
            if not c.obj(p, item, ("id", "reason", "owner", "expires"), ("id", "reason", "owner", "expires")):
                continue
            good = True
            good &= c.text(p + ".id", item.get("id"), None, 1, 60) if "id" in item else False
            good &= c.text(p + ".reason", item.get("reason"), None, 10, 300) if "reason" in item else False
            good &= c.text(p + ".owner", item.get("owner"), _OWNER, 1, 80) if "owner" in item else False
            good &= c.text(p + ".expires", item.get("expires"), _DATE, 10, 10) if "expires" in item else False
            if not good:
                continue
            if item["id"] not in ov.CATALOGUE:
                c.error(p + ".id", "unknown_override", "is not in the catalogue (see docs/CONFIG.md)")
                continue
            if item["id"] in declared:
                c.error(p + ".id", "duplicate", "is listed more than once")
                continue
            try:
                expires = date.fromisoformat(item["expires"])
            except ValueError:
                c.error(p + ".expires", "invalid_date", "is not a real calendar date")
                continue
            declared[item["id"]] = (p, expires)
            if expires < today:
                c.error(p + ".expires", "override_expired", "has passed: fix the setting or renew the override on purpose")
            elif expires > today + timedelta(days=cap):
                c.error(p + ".expires", "override_too_long", f"is more than {cap} days away (the limit for a {environment} project)")
            elif (expires - today).days <= EXPIRING_SOON_DAYS:
                c.warn(p + ".expires", "override_expiring", f"is {(expires - today).days} day(s) away")
    needed = set()
    for override_id, path, what in weakened:
        needed.add(override_id)
        if override_id not in declared:
            c.error(path, "needs_override", f"{what}: set it back, or add an override with id '{override_id}', a reason, an owner and an expiry date")
    for override_id, (p, _) in declared.items():
        if override_id not in needed:
            c.warn(p, "unused_override", "nothing in this file needs it: remove it")
