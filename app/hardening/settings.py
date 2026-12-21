"""Hardening settings, read from the environment. Secure by default:

* authentication is ENFORCED unless HERMES_AUTH_MODE=disabled, and disabled is refused when HERMES_ENV=production
  (the default), so running unauthenticated takes two deliberate settings, not a forgotten one;
* with auth enforced and no API keys configured, protected endpoints answer 503 AUTH_NOT_CONFIGURED (fail closed)
  and the server refuses to start when run through uvicorn (lifespan check).
"""
import ipaddress
import os
import re
from dataclasses import dataclass
from typing import Mapping, Optional, Tuple
from urllib.parse import urlsplit

from .. import config  # noqa: F401  (importing it loads .env into os.environ)
from . import redaction
from .limits import MAX_BODY_BYTES

ENVS = ("production", "development", "test")
AUTH_MODES = ("enforced", "disabled")
LOG_FORMATS = ("json", "text")
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
STARTUP_CHECK_MODES = ("enforce", "warn", "off")
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


class ConfigError(Exception):
    """Unsafe or malformed configuration. Raised at start-up, never swallowed. Messages name the VARIABLE and, for a
    malformed value, a short scrubbed copy of it: a secret pasted into the wrong variable must not end up in a log."""


# Case-insensitive on purpose: some settings are upper-cased before they are judged (HERMES_LOG_LEVEL), and an upper-cased key is still a key.
# The shapes are the ones every other channel uses (hardening/redaction.py), plus anything after a bare "bearer": a value that
# is being quoted back in an error is judged more strictly than one in a log, because a person will paste the error into a ticket.
_BARE_BEARER = re.compile(r"bearer\s+\S+", re.IGNORECASE)


def _shown(value, limit: int = 40) -> str:
    """A value as it may appear in an error message: secret-shaped text removed, long text cut."""
    text = _BARE_BEARER.sub("Bearer [REDACTED]", redaction.redact_secrets(str(value)))
    text = re.sub(r"(?i)(hpk_|sk-ant-)\S{1,}", r"\1[REDACTED]", text)       # a short or malformed key is still shown as a key
    return repr(text if len(text) <= limit else text[:limit] + "...")


def _split(env: Mapping[str, str], name: str) -> Tuple[str, ...]:
    return tuple(p.strip() for p in (env.get(name) or "").split(",") if p.strip())


def _origin(name: str, value: str) -> str:
    """One CORS origin: scheme://host[:port] and nothing else. A wildcard is never accepted: the API takes bearer tokens,
    and an origin allow-list is only a policy if it lists origins."""
    if value == "*" or "*" in value:
        raise ConfigError(f"{name} must list explicit origins; a wildcard is not allowed")
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.path not in ("", "/") \
            or parts.query or parts.fragment or parts.username or parts.password:
        raise ConfigError(f"{name}: {_shown(value)} is not an origin (expected scheme://host[:port], e.g. https://hermes.example.com)")
    try:
        port = parts.port
    except ValueError:
        raise ConfigError(f"{name}: {_shown(value)} has an invalid port") from None
    host = parts.hostname.lower()
    host = f"[{host}]" if ":" in host else host
    return f"{parts.scheme}://{host}" + (f":{port}" if port else "")


def _network(name: str, value: str) -> str:
    try:
        return str(ipaddress.ip_network(value, strict=False))
    except ValueError:
        raise ConfigError(f"{name}: {_shown(value)} is not an IP address or CIDR network (e.g. 10.0.0.5 or 10.0.0.0/24)") from None


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {_shown(raw)}") from None
    if value < 0:
        raise ConfigError(f"{name} must be >= 0, got {value}")
    return value


def _bool(env: Mapping[str, str], name: str) -> Optional[bool]:
    raw = env.get(name)
    if raw is None:
        return None
    v = raw.strip().lower()
    if v in _TRUE:
        return True
    if v in _FALSE:
        return False
    raise ConfigError(f"{name} must be true or false, got {_shown(raw)}")


@dataclass(frozen=True)
class Settings:
    env: str = "production"
    auth_mode: str = "enforced"
    api_keys_file: Optional[str] = None
    api_keys_json: Optional[str] = None
    rate_limit_per_minute: int = 120          # reads, per principal; 0 = unlimited
    rate_limit_writes_per_minute: int = 30    # POSTs, per principal; 0 = unlimited
    auth_fail_limit_per_minute: int = 10      # failed logins per client IP before 401 turns into 429; 0 = off
    probe_limit_per_minute: int = 8           # per principal: requests with attack-shaped text, or to paths that are not routes; 0 = off
    max_body_bytes: int = MAX_BODY_BYTES
    require_idempotency_key: bool = False     # True: every POST must carry Idempotency-Key
    idempotency_ttl_seconds: int = 24 * 3600
    idempotency_lock_seconds: int = 60        # how long an unfinished request holds its key
    enable_docs: Optional[bool] = None        # None = on only when auth is disabled (local dev)
    ops_db_path: str = ":memory:"             # security events + idempotency keys (same file as the domain DB by default)
    # --- operations (docs/OPERATIONS.md) ---
    db_path: str = ":memory:"                 # the decision database (HERMES_DB_PATH; the environment default is hermes.db)
    log_format: str = "json"                  # json = one object per line (production); text = for a developer's terminal
    log_level: str = "INFO"
    startup_checks: str = "enforce"           # enforce: a failed integrity / hash-chain check stops start-up; warn; off
    auto_migrate: bool = True                 # False: a database that needs migrating stops start-up until you migrate it
    shutdown_grace_seconds: int = 20          # how long to wait for running requests before closing the databases
    backup_dir: str = "backups"               # where start-up writes its pre-migration backup (and the CLI default)
    db_busy_timeout_ms: int = 5000            # longest a request waits for the database (lock or SQLite busy) before 503
    # --- deployment boundary (docs/DEPLOYMENT.md) ---
    trusted_proxies: Tuple[str, ...] = ()     # reverse proxies (IP / CIDR) whose X-Forwarded-* headers are believed
    require_https: bool = False               # refuse a request a trusted proxy says arrived over plain http
    hsts_seconds: int = 0                     # >0 sends Strict-Transport-Security with this max-age; 0 = off
    cors_allowed_origins: Tuple[str, ...] = ()  # exact browser origins allowed to call the API; none = no CORS at all
    ai_timeout_seconds: int = 60              # the whole Claude call, per attempt
    ai_max_retries: int = 2                   # automatic retries of a failed Claude call (connection, 429, 5xx)
    prompt_file: Optional[str] = None         # a deployment's own system prompt, kept outside the repository (docs/CONFIDENTIALITY.md)

    @property
    def docs_enabled(self) -> bool:
        return self.enable_docs if self.enable_docs is not None else self.auth_mode == "disabled"

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "Settings":
        env = os.environ if environ is None else environ
        return cls(
            env=env.get("HERMES_ENV", "production").strip().lower(),
            auth_mode=env.get("HERMES_AUTH_MODE", "enforced").strip().lower(),
            api_keys_file=(env.get("HERMES_API_KEYS_FILE") or "").strip() or None,
            api_keys_json=(env.get("HERMES_API_KEYS") or "").strip() or None,
            rate_limit_per_minute=_int(env, "HERMES_RATE_LIMIT_PER_MINUTE", 120),
            rate_limit_writes_per_minute=_int(env, "HERMES_RATE_LIMIT_WRITES_PER_MINUTE", 30),
            auth_fail_limit_per_minute=_int(env, "HERMES_AUTH_FAIL_LIMIT_PER_MINUTE", 10),
            probe_limit_per_minute=_int(env, "HERMES_PROBE_LIMIT_PER_MINUTE", 8),
            max_body_bytes=_int(env, "HERMES_MAX_BODY_BYTES", MAX_BODY_BYTES),
            require_idempotency_key=bool(_bool(env, "HERMES_REQUIRE_IDEMPOTENCY_KEY")),
            idempotency_ttl_seconds=_int(env, "HERMES_IDEMPOTENCY_TTL_SECONDS", 24 * 3600),
            idempotency_lock_seconds=_int(env, "HERMES_IDEMPOTENCY_LOCK_SECONDS", 60),
            enable_docs=_bool(env, "HERMES_ENABLE_DOCS"),
            ops_db_path=env.get("HERMES_OPS_DB_PATH") or env.get("HERMES_DB_PATH") or "hermes.db",
            db_path=env.get("HERMES_DB_PATH") or "hermes.db",
            log_format=env.get("HERMES_LOG_FORMAT", "json").strip().lower(),
            log_level=env.get("HERMES_LOG_LEVEL", "INFO").strip().upper(),
            startup_checks=env.get("HERMES_STARTUP_CHECKS", "enforce").strip().lower(),
            auto_migrate=True if _bool(env, "HERMES_AUTO_MIGRATE") is None else bool(_bool(env, "HERMES_AUTO_MIGRATE")),
            shutdown_grace_seconds=_int(env, "HERMES_SHUTDOWN_GRACE_SECONDS", 20),
            backup_dir=(env.get("HERMES_BACKUP_DIR") or "").strip() or "backups",
            db_busy_timeout_ms=_int(env, "HERMES_DB_BUSY_TIMEOUT_MS", 5000),
            trusted_proxies=tuple(_network("HERMES_TRUSTED_PROXIES", p) for p in _split(env, "HERMES_TRUSTED_PROXIES")),
            require_https=bool(_bool(env, "HERMES_REQUIRE_HTTPS")),
            hsts_seconds=_int(env, "HERMES_HSTS_SECONDS", 0),
            cors_allowed_origins=tuple(dict.fromkeys(_origin("HERMES_CORS_ALLOWED_ORIGINS", o)
                                                     for o in _split(env, "HERMES_CORS_ALLOWED_ORIGINS"))),
            ai_timeout_seconds=_int(env, "HERMES_AI_TIMEOUT_SECONDS", 60),
            ai_max_retries=_int(env, "HERMES_AI_MAX_RETRIES", 2),
            prompt_file=(env.get("HERMES_PROMPT_FILE") or "").strip() or None,
        )

    def validate(self) -> "Settings":
        if self.env not in ENVS:
            raise ConfigError(f"HERMES_ENV must be one of {ENVS}, got {_shown(self.env)}")
        if self.auth_mode not in AUTH_MODES:
            raise ConfigError(f"HERMES_AUTH_MODE must be one of {AUTH_MODES}, got {_shown(self.auth_mode)}")
        if self.auth_mode == "disabled" and self.env == "production":
            raise ConfigError("HERMES_AUTH_MODE=disabled is not allowed when HERMES_ENV=production. "
                              "For local use set HERMES_ENV=development; otherwise configure API keys.")
        if self.api_keys_file and self.api_keys_json:
            raise ConfigError("Set only one of HERMES_API_KEYS_FILE and HERMES_API_KEYS")
        if self.max_body_bytes < 1024:
            raise ConfigError("HERMES_MAX_BODY_BYTES must be at least 1024")
        if self.idempotency_ttl_seconds < 1 or self.idempotency_lock_seconds < 1:
            raise ConfigError("idempotency TTL and lock seconds must be at least 1")
        if self.log_format not in LOG_FORMATS:
            raise ConfigError(f"HERMES_LOG_FORMAT must be one of {LOG_FORMATS}, got {_shown(self.log_format)}")
        if self.log_level not in LOG_LEVELS:
            raise ConfigError(f"HERMES_LOG_LEVEL must be one of {LOG_LEVELS}, got {_shown(self.log_level)}")
        if self.startup_checks not in STARTUP_CHECK_MODES:
            raise ConfigError(f"HERMES_STARTUP_CHECKS must be one of {STARTUP_CHECK_MODES}, got {_shown(self.startup_checks)}")
        if not 0 <= self.shutdown_grace_seconds <= 300:
            raise ConfigError("HERMES_SHUTDOWN_GRACE_SECONDS must be between 0 and 300")
        if not 100 <= self.db_busy_timeout_ms <= 60_000:
            raise ConfigError("HERMES_DB_BUSY_TIMEOUT_MS must be between 100 and 60000")
        if not 0 <= self.hsts_seconds <= 63_072_000:
            raise ConfigError("HERMES_HSTS_SECONDS must be between 0 and 63072000 (two years)")
        if not 1 <= self.ai_timeout_seconds <= 600:
            raise ConfigError("HERMES_AI_TIMEOUT_SECONDS must be between 1 and 600")
        if not 0 <= self.ai_max_retries <= 5:
            raise ConfigError("HERMES_AI_MAX_RETRIES must be between 0 and 5")
        return self
