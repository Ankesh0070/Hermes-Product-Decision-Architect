"""Who the API says the operator is. Built only from GET /me; nothing here is guessed or stored client-side."""
from dataclasses import dataclass
from typing import Optional

from .client import ApiProblem


@dataclass(frozen=True)
class Identity:
    key_id: str
    actor: Optional[str]
    role: str
    permissions: frozenset
    auth_mode: str

    @classmethod
    def from_me(cls, body) -> "Identity":
        try:
            return cls(key_id=str(body["id"]), actor=body.get("actor"), role=str(body["role"]),
                       permissions=frozenset(str(p) for p in body["permissions"]), auth_mode=str(body["auth_mode"]))
        except (KeyError, TypeError, AttributeError):
            raise ApiProblem("unexpected", "The API's answer to /me is not in the expected shape.") from None

    def can(self, permission: Optional[str]) -> bool:
        return permission is None or permission in self.permissions

    @property
    def auth_disabled(self) -> bool:
        return self.auth_mode == "disabled"

    @property
    def display_name(self) -> str:
        return self.actor or ("Local development (no authentication)" if self.auth_disabled else self.key_id)
