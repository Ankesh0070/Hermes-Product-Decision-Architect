"""Who is asking, read in one place for the journal's keys, the release of a request id and the records.

A caller is what secbase takes: an object or a mapping. Who they are is their `id` and the tenant they name, and nothing
else about them: a new session, another role or another order of the same fields is the same caller. A string or a number
is its own id.

A request id is held under a tenant (`tenant_of_request`), not under a user.
"""
import json
import re
from collections.abc import Mapping
from typing import Any, Optional

TENANT_FIELDS = ("tenant_id", "org_id")          # what secbase's presets call a caller's tenant
FIELD_NAME = re.compile(r"[a-z][a-z0-9_]{0,40}")  # as secbase's auth.tenant_key is written
TENANT_CONFLICT, TENANT_REQUIRED = "tenant_identity_conflict", "tenant_identity_required"


def _field(principal: Any, name: str) -> Any:
    if isinstance(principal, Mapping):
        return principal.get(name)
    return getattr(principal, name, None)


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _plain(value: Any) -> Optional[str]:
    """One id or tenant as a string. None where it does not name one: nothing, blank, a truth value, several at once, or a
    thing whose only text is its address."""
    if _blank(value) or isinstance(value, (bool, bytes, Mapping, list, tuple, set, frozenset)) or callable(value):
        return None
    kind = type(value)
    if kind.__str__ is object.__str__ and kind.__repr__ is object.__repr__:
        return None
    text = str(value)
    return text if text.strip() else None


def id_of(principal: Any) -> Optional[str]:
    """The caller's id, None for no caller and for one whose id can not be read."""
    if principal is None:
        return None
    try:
        return _plain(principal if isinstance(principal, (str, int)) else _field(principal, "id"))
    except Exception:                                    # noqa: BLE001 - an id that can not be read names nobody
        return None


def log_id(principal: Any) -> Optional[str]:
    """The id as it is written to the log and the journal's records: nothing else about the caller goes there."""
    found = id_of(principal)
    return None if found is None else found[:64]


def caller_of(principal: Any, tenant_key: str = "") -> Optional[tuple]:
    """(id, ((field, tenant), ...)): all of what says who a caller is. `tenant_key` is a tenant field the application names
    beside TENANT_FIELDS. None when it can not be told."""
    own = id_of(principal)
    if own is None:
        return None
    if isinstance(principal, (str, int)):
        return own, ()
    names = TENANT_FIELDS if not tenant_key or tenant_key in TENANT_FIELDS else (*TENANT_FIELDS, tenant_key)
    tenants = []
    try:
        for name in names:
            value = _field(principal, name)
            if _blank(value):                            # no tenant under this name
                continue
            named = _plain(value)
            if named is None:                            # a tenant is named and can not be read: nobody's
                return None
            tenants.append((name, named))
    except Exception:                                    # noqa: BLE001
        return None
    return own, tuple(tenants)


def known_caller(principal: Any, tenant_key: str = "") -> Optional[str]:
    """Who is asking, as the journal's keys know it. "" for no caller at all, None for one who can not be told apart from
    another: then nothing may be keyed on them."""
    if principal is None:
        return ""
    who = caller_of(principal, tenant_key)
    return None if who is None else json.dumps([who[0], [list(pair) for pair in who[1]]])


def caller_key(principal: Any, tenant_key: str = "") -> str:
    """`known_caller`, raising for a caller who can not be told apart."""
    found = known_caller(principal, tenant_key)
    if found is None:
        raise ValueError("a caller needs an id, and each tenant it names, as one plain value")
    return found


def tenant_of_request(principal: Any, field: str, single: str) -> tuple:
    """(tenant, "") under which this caller's request ids are held, else ("", why they are turned down).

    `field` is the one configured tenant field and `single` the tenant of an application that declares it has only one.
    Nothing else stands in: not another tenant field and not the caller's id. Raises where neither is configured, and for a
    caller who can not be told apart."""
    if not field and not single:
        raise ValueError("a request id is held under a tenant: name the field (VerificationPolicy.tenant_key or the Guard's "
                         "auth.tenant_key), or declare single_tenant")
    named: dict = {}
    if principal is not None:
        who = caller_of(principal, field)
        if who is None:
            raise ValueError("a caller needs an id, and each tenant it names, as one plain value")
        named = dict(who[1])
    if single:                  # one tenant: a caller may name none or that one, under any tenant field
        return ("", TENANT_CONFLICT) if any(value != single for value in named.values()) else (single, "")
    return (named[field], "") if field in named else ("", TENANT_REQUIRED)


def tenant_key_of(runner: Any, chosen: str = "") -> str:
    """The tenant field of the application: the one its policy names, or the one in the file of the secbase Guard that made
    the runner. Two that differ are refused."""
    owner = getattr(getattr(runner, "authorize", None), "__self__", None)
    found = getattr(getattr(owner, "config", None), "tenant_key", None)
    found = found if isinstance(found, str) else ""
    if chosen and found and chosen != found:
        raise ValueError("the policy and the guard name different tenant keys")
    return chosen or found
