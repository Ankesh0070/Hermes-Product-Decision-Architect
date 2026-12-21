"""The production gate: what "configured for production" means, checked rather than hoped for.

`Settings.validate()` rejects values that are malformed or flatly unsafe in ANY environment (auth disabled in
production, a bad enum, a wildcard CORS origin). This module is stricter, and only for HERMES_ENV=production: it asks
whether the deployment as a whole is one an operator should be willing to run, and it is the same check in three places:

    python -m app.operations check-config     what an operator (or a CI job) runs before a deploy
    python -m app.operations serve            refuses to start on any ERROR
    app.api:app                               (what uvicorn imports) refuses to start on any ERROR, so `uvicorn app.api:app`
                                              cannot be a way around the gate

ERROR   the service must not start: it would be insecure, would lose data, or could not do its job.
WARNING it can start, but an operator should read it: a weaker posture or a missing safeguard, never a broken one.

Messages name the VARIABLE and what is wrong. They never contain a value that could be a secret (API keys, the key
file's contents, ANTHROPIC_API_KEY); the tests plant canary secrets in every input and look for them in every output.
Development and test environments are not judged: they get one warning saying so.
"""
import dataclasses
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Mapping, Optional

from ..operations.database import is_memory
from .auth import KeyStore
from .settings import ConfigError, Settings

ERROR, WARNING = "error", "warning"

# Every HERMES_* variable the application reads. tests/test_production_gate.py proves this is complete (it scans the
# source), so a variable added to the code without being added here fails the build; that is what makes "unknown
# HERMES_* variable" a trustworthy typo detector instead of noise.
KNOWN_VARIABLES = frozenset({
    "HERMES_ENV", "HERMES_AUTH_MODE", "HERMES_API_KEYS_FILE", "HERMES_API_KEYS", "HERMES_RATE_LIMIT_PER_MINUTE",
    "HERMES_RATE_LIMIT_WRITES_PER_MINUTE", "HERMES_AUTH_FAIL_LIMIT_PER_MINUTE", "HERMES_MAX_BODY_BYTES",
    "HERMES_REQUIRE_IDEMPOTENCY_KEY", "HERMES_IDEMPOTENCY_TTL_SECONDS", "HERMES_IDEMPOTENCY_LOCK_SECONDS",
    "HERMES_ENABLE_DOCS", "HERMES_OPS_DB_PATH", "HERMES_DB_PATH", "HERMES_LOG_FORMAT", "HERMES_LOG_LEVEL",
    "HERMES_STARTUP_CHECKS", "HERMES_AUTO_MIGRATE", "HERMES_SHUTDOWN_GRACE_SECONDS", "HERMES_BACKUP_DIR",
    "HERMES_DB_BUSY_TIMEOUT_MS", "HERMES_TRUSTED_PROXIES", "HERMES_REQUIRE_HTTPS", "HERMES_HSTS_SECONDS",
    "HERMES_CORS_ALLOWED_ORIGINS", "HERMES_AI_TIMEOUT_SECONDS", "HERMES_AI_MAX_RETRIES", "HERMES_PROBE_LIMIT_PER_MINUTE",
    "HERMES_PROMPT_FILE",
    # not part of Settings: the application and the operator console read these themselves
    "HERMES_MODEL", "HERMES_MIN_N", "HERMES_API_URL", "HERMES_API_KEY", "HERMES_UI_ALLOW_ENV_KEY",
    "HERMES_UI_SESSION_IDLE_MINUTES", "HERMES_UI_SESSION_MAX_HOURS",
})

MAX_COMFORTABLE_BODY = 1024 * 1024


@dataclass(frozen=True)
class Finding:
    severity: str
    variable: str
    message: str

    def as_dict(self) -> dict:
        return {"severity": self.severity, "variable": self.variable, "message": self.message}


def _is_set(environ: Mapping[str, str], name: str) -> bool:
    return bool((environ.get(name) or "").strip())


def _nearest_existing(path: Path) -> Optional[Path]:
    for candidate in (path, *path.parents):
        if candidate.exists():
            return candidate
    return None


def _writable_place(path_text: str) -> Optional[str]:
    """None when `path_text` (a directory, or a file that may not exist yet) can be written; else a short reason."""
    path = Path(path_text)
    anchor = path if path.is_dir() else path.parent
    existing = _nearest_existing(anchor)
    if existing is None:
        return "its parent directory does not exist"
    if existing != anchor:
        return f"the directory {anchor} does not exist (create it, owned by the service user)"
    if not existing.is_dir():
        return "its parent is not a directory"
    if not os.access(existing, os.W_OK | os.X_OK):
        return f"the service user cannot write to {existing}"
    if path.exists() and path.is_file() and not os.access(path, os.W_OK):
        return "the file exists but the service user cannot write to it"
    if path.exists() and path.is_dir() and path != anchor:
        return "it is a directory, not a file"
    return None


def assess(settings: Settings, environ: Optional[Mapping[str, str]] = None, *, filesystem: bool = True,
           now: Optional[datetime] = None) -> List[Finding]:
    """Every problem with this configuration as a production deployment, errors first. `environ` is the raw environment
    the settings came from (to tell "set on purpose" from "defaulted", and to spot variables that are not ours);
    `filesystem=False` skips the checks that need the target machine's disk (a CI job validating a file)."""
    env = os.environ if environ is None else environ
    if settings.env != "production":
        return [Finding(WARNING, "HERMES_ENV", f"HERMES_ENV={settings.env}: the production checks were not applied. "
                        "This profile is for a developer's machine or an automated test, not for serving people.")]
    found: List[Finding] = []

    def error(variable: str, message: str) -> None:
        found.append(Finding(ERROR, variable, message))

    def warn(variable: str, message: str) -> None:
        found.append(Finding(WARNING, variable, message))

    # ---- authentication ----
    if settings.auth_mode != "enforced":
        error("HERMES_AUTH_MODE", "authentication must be enforced in production")
    key_var = "HERMES_API_KEYS_FILE" if settings.api_keys_file or not settings.api_keys_json else "HERMES_API_KEYS"
    if not settings.api_keys_file and not settings.api_keys_json:
        error("HERMES_API_KEYS_FILE", "no API keys are configured: nobody could sign in. Create keys with "
              "`python -m app.hardening.keytool new` and point HERMES_API_KEYS_FILE at the key file")
    else:
        try:
            store = KeyStore.from_settings(settings)
        except ConfigError as exc:
            error(key_var, str(exc))
        else:
            _assess_keys(store, now or datetime.now(timezone.utc), key_var, settings, filesystem, error, warn)

    # ---- the databases ----
    explicit_db = _is_set(env, "HERMES_DB_PATH")
    for variable, path in (("HERMES_DB_PATH", settings.db_path), ("HERMES_OPS_DB_PATH", settings.ops_db_path)):
        if is_memory(path):
            error(variable, "points at an in-memory database: every decision, security event and idempotency key "
                  "would be lost on restart")
    if not explicit_db:
        error("HERMES_DB_PATH", "is not set. The default `hermes.db` is relative to whatever directory the process "
              "starts in, so a restart from another directory would silently begin with an empty database")
    elif not is_memory(settings.db_path) and not Path(settings.db_path).is_absolute():
        warn("HERMES_DB_PATH", "is a relative path; use an absolute path on a volume that is backed up")
    if filesystem:
        seen = set()
        for variable, path in (("HERMES_DB_PATH", settings.db_path), ("HERMES_OPS_DB_PATH", settings.ops_db_path)):
            if is_memory(path) or path in seen:
                continue
            seen.add(path)
            problem = _writable_place(path)
            if problem:
                error(variable, f"cannot be used: {problem}")
    if not _is_set(env, "HERMES_BACKUP_DIR"):
        warn("HERMES_BACKUP_DIR", "is not set; backups and the pre-migration backup go to `backups` relative to the "
             "working directory. Point it at a directory on a different disk from the database")
    elif filesystem:
        problem = _writable_place(settings.backup_dir)
        if problem:
            error("HERMES_BACKUP_DIR", f"cannot be used: {problem}")

    # ---- safeguards that must not be switched off ----
    if settings.startup_checks != "enforce":
        error("HERMES_STARTUP_CHECKS", f"is `{settings.startup_checks}`: a corrupt database or a broken hash chain would "
              "not stop the start. Production must use `enforce`")
    if settings.docs_enabled:
        error("HERMES_ENABLE_DOCS", "would publish the API schema to anyone who can reach the server; keep it off")
    for variable, value in (("HERMES_RATE_LIMIT_PER_MINUTE", settings.rate_limit_per_minute),
                            ("HERMES_RATE_LIMIT_WRITES_PER_MINUTE", settings.rate_limit_writes_per_minute),
                            ("HERMES_AUTH_FAIL_LIMIT_PER_MINUTE", settings.auth_fail_limit_per_minute),
                            ("HERMES_PROBE_LIMIT_PER_MINUTE", settings.probe_limit_per_minute)):
        if value <= 0:
            error(variable, "is 0, which means unlimited. Set a real limit (a large number if you truly want it "
                  "loose); an unlimited limit is not a decision, it is an absence of one")
    if not settings.require_idempotency_key:
        error("HERMES_REQUIRE_IDEMPOTENCY_KEY", "is off: a client that retries a timed-out POST could record an "
              "approval twice. Production requires every POST to carry an Idempotency-Key")
    if settings.log_level == "DEBUG":
        error("HERMES_LOG_LEVEL", "DEBUG also turns on debug logging in the libraries Hermes uses, which can include "
              "request detail. Use INFO")
    if settings.log_format != "json":
        warn("HERMES_LOG_FORMAT", "is not `json`; log shippers and the runbook queries expect one JSON object per line")
    if settings.max_body_bytes > MAX_COMFORTABLE_BODY:
        warn("HERMES_MAX_BODY_BYTES", f"is above {MAX_COMFORTABLE_BODY} bytes; no endpoint needs a body that large")

    # ---- the network boundary (docs/DEPLOYMENT.md) ----
    if not settings.require_https:
        warn("HERMES_REQUIRE_HTTPS", "is off: a trusted proxy that forwards a plain-http request would be served. "
             "Turn it on once the proxy sends X-Forwarded-Proto")
    if settings.hsts_seconds == 0:
        warn("HERMES_HSTS_SECONDS", "is 0, so no Strict-Transport-Security header is sent. Set it (31536000 is one year) "
             "once HTTPS works, unless the proxy already sends it")
    if not settings.trusted_proxies:
        warn("HERMES_TRUSTED_PROXIES", "is empty: X-Forwarded-For is ignored, so behind a proxy every request appears "
             "to come from the proxy and the per-address login throttle would lock everyone out together")
    for origin in settings.cors_allowed_origins:
        if origin.startswith("http://") and not origin.startswith(("http://localhost", "http://127.0.0.1", "http://[::1]")):
            warn("HERMES_CORS_ALLOWED_ORIGINS", f"allows a cleartext origin ({origin}); use https")

    # ---- things that are probably mistakes ----
    if not _is_set(env, "ANTHROPIC_API_KEY"):
        warn("ANTHROPIC_API_KEY", "is not set in the environment. Proposals will answer 503 unless the Anthropic SDK "
             "finds credentials some other way; every other endpoint is unaffected")
    unknown = sorted(name for name in env if name.upper().startswith("HERMES_") and name.upper() not in KNOWN_VARIABLES)
    if unknown:
        warn("HERMES_*", "these variables are not read by Hermes and have no effect (a typo?): " + ", ".join(unknown))
    found.sort(key=lambda f: (f.severity != ERROR, f.variable))
    return found


def _assess_keys(store: KeyStore, now: datetime, variable: str, settings: Settings, filesystem: bool, error, warn) -> None:
    live = [k for k in store.keys if k.expires_at is None or k.expires_at > now]
    expired = [k for k in store.keys if k.expires_at is not None and k.expires_at <= now]
    if not live:
        error(variable, f"holds {len(store)} key(s) but none is usable: " + ("all have expired" if expired else "the file is empty"))
        return
    if not any(k.role in ("approver", "admin") for k in live):
        warn(variable, "has no live key with the role approver or admin, so nobody can approve a decision")
    if expired:
        warn(variable, "contains expired keys (they are refused, but remove them): " + ", ".join(sorted(k.id for k in expired)))
    immortal = sorted(k.id for k in live if k.expires_at is None)
    if immortal:
        warn(variable, "contains keys that never expire (give production keys an expiry and rotate them): "
             + ", ".join(immortal))
    if filesystem and settings.api_keys_file and os.name != "nt":
        try:
            mode = os.stat(settings.api_keys_file).st_mode
        except OSError:
            return
        if mode & 0o077:
            warn(variable, "is readable by users other than its owner (chmod 600); it holds digests, not keys, but "
                 "digests identify who has access")


def key_summary(settings: Settings, now: Optional[datetime] = None) -> Optional[dict]:
    """Counts only (and key ids, which are public identifiers); never a digest, never a key. None if unreadable."""
    try:
        store = KeyStore.from_settings(settings)
    except ConfigError:
        return None
    now = now or datetime.now(timezone.utc)
    live = [k for k in store.keys if k.expires_at is None or k.expires_at > now]
    roles: dict = {}
    for k in live:
        roles[k.role] = roles.get(k.role, 0) + 1
    return {"total": len(store), "live": len(live), "expired": len(store) - len(live), "live_by_role": roles}


def effective_config(settings: Settings) -> dict:
    """The settings in force, safe to log or print: inline key JSON is replaced, everything else is a setting, not a secret."""
    out: dict = {}
    for field in dataclasses.fields(settings):
        value = getattr(settings, field.name)
        if field.name == "api_keys_json":
            value = None if value is None else "[inline JSON: not shown]"
        elif isinstance(value, tuple):
            value = list(value)
        out[field.name] = value
    out["docs_enabled"] = settings.docs_enabled
    return out


def report(settings: Settings, environ: Optional[Mapping[str, str]] = None, *, filesystem: bool = True) -> dict:
    findings = assess(settings, environ, filesystem=filesystem)
    return {"ok": not any(f.severity == ERROR for f in findings), "profile": settings.env,
            "errors": [f.as_dict() for f in findings if f.severity == ERROR],
            "warnings": [f.as_dict() for f in findings if f.severity == WARNING],
            "keys": key_summary(settings), "config": effective_config(settings)}


def enforce(settings: Settings, environ: Optional[Mapping[str, str]] = None) -> None:
    """Raise ConfigError, naming every ERROR, if this is a production configuration that must not be served."""
    errors = [f for f in assess(settings, environ) if f.severity == ERROR]
    if errors:
        raise ConfigError(f"Refusing to start: HERMES_ENV=production and {len(errors)} problem(s) must be fixed "
                          "(run `python -m app.operations check-config` for the full report):\n"
                          + "\n".join(f"  - {f.variable}: {f.message}" for f in errors))
