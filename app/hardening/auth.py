"""API-key authentication. Keys are random 256-bit secrets; the server stores only their SHA-256 digest.

A plain fast hash is the right tool here (not bcrypt): the keys are long random machine secrets, not
human-chosen passwords, so there is nothing to brute-force or dictionary-attack. Comparison is constant-time
and always walks the whole key list, so timing does not reveal which key matched.
"""
import hashlib
import hmac
import json
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from .limits import LEN_ACTOR
from .policy import PERMISSIONS, ROLE_PERMISSIONS, ROLES
from .settings import ConfigError, Settings

KEY_PREFIX = "hpk_"                      # recognisable, so secret scanners (and our hygiene check) can flag leaks
_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")


def generate_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Principal:
    id: str                              # the key id: what rate limits and security events are keyed on
    actor: Optional[str]                 # the name this caller may use as approver/author/reviewer; None = unbound (dev)
    role: str
    anonymous: bool = False

    @property
    def permissions(self) -> frozenset:
        return ROLE_PERMISSIONS[self.role]


DEV_PRINCIPAL = Principal(id="dev-anonymous", actor=None, role="admin", anonymous=True)


@dataclass(frozen=True)
class ApiKey:
    id: str
    actor: str
    role: str
    sha256: str
    expires_at: Optional[datetime] = None


@dataclass(frozen=True)
class AuthResult:
    principal: Optional[Principal]
    reason: str                          # ok | unknown_key | expired
    key_id: Optional[str] = None


def _parse_expiry(value, key_id: str) -> Optional[datetime]:
    if value in (None, ""):
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise ConfigError(f"API key {key_id!r}: expires_at must be an ISO date or datetime, got {value!r}") from None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _parse_entry(raw, index: int) -> ApiKey:
    if not isinstance(raw, dict):
        raise ConfigError(f"API key entry #{index} must be an object")
    key_id = raw.get("id")
    if not isinstance(key_id, str) or not _ID_RE.fullmatch(key_id):
        raise ConfigError(f"API key entry #{index}: id must match [A-Za-z0-9_.-]{{1,64}}")
    role = raw.get("role")
    if role not in ROLES:
        raise ConfigError(f"API key {key_id!r}: role must be one of {list(ROLES)}")
    digest = raw.get("sha256")
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise ConfigError(f"API key {key_id!r}: sha256 must be 64 lowercase hex characters "
                          "(store the digest, never the key itself)")
    actor = raw.get("actor", key_id)
    if not isinstance(actor, str) or not actor.strip() or len(actor) > LEN_ACTOR:
        raise ConfigError(f"API key {key_id!r}: actor must be a non-empty string of at most {LEN_ACTOR} characters")
    return ApiKey(key_id, actor, role, digest, _parse_expiry(raw.get("expires_at"), key_id))


class KeyStore:
    def __init__(self, keys: list):
        ids, digests = set(), set()
        for k in keys:
            if k.id in ids:
                raise ConfigError(f"duplicate API key id {k.id!r}")
            if k.sha256 in digests:
                raise ConfigError(f"API key {k.id!r} has the same digest as another key")
            ids.add(k.id)
            digests.add(k.sha256)
        self._keys = tuple(keys)

    def __len__(self) -> int:
        return len(self._keys)

    @property
    def keys(self) -> tuple:
        return self._keys

    @classmethod
    def from_json(cls, text: str) -> "KeyStore":
        try:
            data = json.loads(text)
        except ValueError as e:
            raise ConfigError(f"API key configuration is not valid JSON: {e.__class__.__name__}") from None
        if isinstance(data, dict):
            data = data.get("keys")
        if not isinstance(data, list):
            raise ConfigError('API key configuration must be a JSON list (or {"keys": [...]})')
        return cls([_parse_entry(raw, i) for i, raw in enumerate(data)])

    @classmethod
    def from_file(cls, path: str) -> "KeyStore":
        try:
            with open(path, encoding="utf-8") as fh:
                return cls.from_json(fh.read())
        except OSError as e:
            raise ConfigError(f"cannot read HERMES_API_KEYS_FILE: {e.strerror or e.__class__.__name__}") from None

    @classmethod
    def from_settings(cls, settings: Settings) -> "KeyStore":
        if settings.api_keys_file:
            return cls.from_file(settings.api_keys_file)
        if settings.api_keys_json:
            return cls.from_json(settings.api_keys_json)
        return cls([])

    def authenticate(self, presented: str, now: Optional[datetime] = None) -> AuthResult:
        digest = hash_key(presented)
        match = None
        for k in self._keys:                         # no early exit: same work whichever key (or none) matches
            if hmac.compare_digest(digest, k.sha256):
                match = k
        if match is None:
            return AuthResult(None, "unknown_key")
        if match.expires_at is not None and (now or datetime.now(timezone.utc)) >= match.expires_at:
            return AuthResult(None, "expired", match.id)
        return AuthResult(Principal(match.id, match.actor, match.role), "ok", match.id)


__all__ = ["KEY_PREFIX", "generate_key", "hash_key", "Principal", "DEV_PRINCIPAL", "ApiKey", "AuthResult",
           "KeyStore", "PERMISSIONS"]
