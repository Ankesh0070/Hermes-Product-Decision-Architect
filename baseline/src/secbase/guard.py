"""The engine, built from a configuration. A project writes `secbase.config.json` and a few lines of glue; this does the wiring.

    cfg = load_config("secbase.config.json")
    guard = Guard(cfg)
    app = guard.shield(app, authenticate=my_authenticate)               # the HTTP door (any ASGI application)
    runner = guard.tool_runner({"lookup_order": lookup_order})          # the tool allow-list, from the file
    rag = SecureRag(model, retriever, **guard.rag_options())            # citations and leak settings, from the file

What the project still supplies, because only the project can: who the caller is (`authenticate`), the handlers of its tools,
its retriever, and, if the file says `rate_store: external`, a rate limiter that all its processes share.

What this class never does is make a setting weaker than the file says or than the secure default allows: the file was
validated before it got here, every override in it is re-checked against today's date (an expired one stops the start), and
each active override is written to the security log every time the application starts.
"""
import logging
from datetime import date
from typing import Any, Callable, Iterable, Mapping, Optional

from .config.model import Config, ConfigError
from .config.validate import Issue, split_access
from .core import events
from .core.ratelimit import InMemoryRateLimiter, RateLimiter
from .core.tools import Tool, ToolRegistry, ToolRunner
from .http.asgi import RoutePolicy, Shield


class NullSink:
    """Used only when the file says `audit.sinks: []` (which needs the override `audit.no_sink`)."""

    def emit(self, event: events.SecurityEvent) -> None:
        return None


class FanoutSink:
    def __init__(self, sinks: Iterable):
        self.sinks = tuple(sinks)

    def emit(self, event: events.SecurityEvent) -> None:
        for sink in self.sinks:
            try:
                sink.emit(event)
            except Exception:                                 # noqa: BLE001 - one broken sink must not hide the event from the others
                logging.getLogger("secbase").exception("security sink failed")


def _get(principal: Any, name: str) -> Any:
    if isinstance(principal, Mapping):
        return principal.get(name)
    return getattr(principal, name, None)


def default_roles_of(principal: Any) -> tuple:
    roles = _get(principal, "roles")
    if isinstance(roles, (list, tuple, set, frozenset)) and all(isinstance(r, str) for r in roles):
        return tuple(roles)
    return ()                                                # a bare string would be read letter by letter: it is not a role list


def default_principal_id(principal: Any) -> str:
    found = _get(principal, "id")
    return "unknown" if found is None else str(found)


class Guard:
    def __init__(self, config: Config, *, sink: Optional[events.EventSink] = None, limiter: Optional[RateLimiter] = None,
                 roles_of: Callable[[Any], Iterable[str]] = default_roles_of,
                 principal_id: Callable[[Any], str] = default_principal_id, today: Optional[date] = None):
        today = today or date.today()
        expired = config.expired_overrides(today)
        if expired:
            raise ConfigError([Issue("error", "overrides", "override_expired", f"'{o.id}' expired on {o.expires.isoformat()}") for o in expired])
        if config.rate_store == "external" and limiter is None:
            raise ConfigError([Issue("error", "deployment.rate_store", "external_rate_store_needs_limiter",
                                     "the file says the rate counters are shared between processes: pass the shared limiter to Guard")])
        self.config, self.profile = config, config.profile
        self.roles_of, self.principal_id = roles_of, principal_id
        self.limiter = limiter if limiter is not None else InMemoryRateLimiter()          # `or` would drop an empty shared limiter
        sinks = [events.LoggingSink(logging.getLogger(config.logger or "secbase.security")) for name in config.sinks if name == "logging"]
        if sink is not None:
            sinks.append(sink)
        self.log = events.SecurityLog(sinks[0] if len(sinks) == 1 else FanoutSink(sinks) if sinks else NullSink(), self.profile)
        self._rank = {role: i for i, role in enumerate(config.roles)}
        for o in config.overrides:
            self.log.record(events.OVERRIDE_ACTIVE, correlation_id="startup", override=o.id, owner=o.owner,
                            expires=o.expires.isoformat(), days_left=(o.expires - today).days)

    # ------------------------------------------------------------------------------ who may do what
    def authorize(self, principal: Any, permission: str) -> bool:
        """'authenticated': any caller. 'role:x': a caller whose highest known role is x or above (auth.roles lists low to high).
        Anything else: no. A caller with no known role never passes a role check."""
        if principal is None or not isinstance(permission, str):
            return False
        family, role = split_access(permission)
        if family == "authenticated":
            return True
        if family == "role" and role in self._rank:
            have = max((self._rank[r] for r in self.roles_of(principal) if r in self._rank), default=-1)
            return have >= self._rank[role]
        return False

    def tenant_of(self, principal: Any) -> Optional[str]:
        """The caller's tenant, read from the attribute or key the file names in auth.tenant_key (None if the file names none)."""
        if self.config.tenant_key is None:
            return None
        found = _get(principal, self.config.tenant_key)
        return None if found is None else str(found)

    # ------------------------------------------------------------------------------ pieces
    def route_policy(self) -> RoutePolicy:
        return RoutePolicy(self.config.route_table())

    def shield(self, app, *, authenticate: Callable[[dict], Any], resolver: Optional[Callable[[dict], Optional[str]]] = None) -> Shield:
        """The HTTP door around an ASGI application. Without a `resolver`, route templates are read from a Starlette or FastAPI app."""
        if resolver is None:
            from .http.starlette_routes import starlette_resolver            # imported here so the engine needs no web framework
            resolver = starlette_resolver(app)
        lim = self.config.limits
        return Shield(app, policy=self.route_policy(), resolver=resolver, authenticate=authenticate, authorize=self.authorize,
                      log=self.log, limiter=self.limiter, profile=self.profile, principal_id=self.principal_id,
                      rate_limit_per_minute=lim.rate_read_per_min, rate_limit_writes_per_minute=lim.rate_write_per_min,
                      probe_limit_per_minute=lim.probe_per_min, max_body_bytes=lim.body_bytes,
                      auth_fail_limit_per_minute=lim.auth_failures_per_min)

    def policy_gaps(self, app) -> tuple:
        """(routes the app has but the file does not list, routes the file lists but the app does not have). Both should be empty."""
        from .http.starlette_routes import policy_gaps
        return policy_gaps(app, self.route_policy())

    def tool_runner(self, handlers: Mapping[str, Callable]) -> ToolRunner:
        """The allow-list is the file's: a tool without a handler, or a handler the file does not list, is an error."""
        listed = {t.name for t in self.config.tools}
        issues = [Issue("error", f"tools.{name}", "missing_handler", "the file lists this tool but no handler was given")
                  for name in sorted(listed - set(handlers))]
        issues += [Issue("error", f"tools.{name}", "unlisted_handler", "a handler was given for a tool the file does not list")
                   for name in sorted(set(handlers) - listed)]
        if issues:
            raise ConfigError(issues)
        registry = ToolRegistry()
        for spec in self.config.tools:
            registry.register(Tool(spec.name, spec.access, dict(spec.params), handlers[spec.name], spec.max_result_chars,
                                   spec.per_minute, spec.with_principal))
        return ToolRunner(registry, authorize=self.authorize, log=self.log, limiter=self.limiter, profile=self.profile,
                          principal_id=self.principal_id)

    def rag_options(self) -> dict:
        """Keyword arguments for SecureRag: the citation and leak settings of the file."""
        return {"require_citations": self.config.require_citations, "strict_leaks": self.config.strict_leaks, "profile": self.profile,
                "log": self.log}
