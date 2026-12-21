"""Starting configurations, one per kind of project. Each one is valid as written and uses the secure defaults.

They are starting points, not recommendations to keep: `secbase init --kind api` writes one, and the project then adds its own
routes, roles, tools and vocabulary. Every preset lists only a health route as public: a route nobody wrote a rule for is
refused, so a new project begins closed.
"""
import copy

_HEALTH = {"match": "GET /health", "access": "public"}
_ROLES = {"roles": ["member", "admin"]}

_BASE = {"version": 1, "audit": {"sinks": ["logging"]}}

PRESETS = {
    "web": {**_BASE, "project": {"name": "my-project", "kind": "web", "level": "L0", "environment": "development"},
            "auth": dict(_ROLES), "routes": [dict(_HEALTH)]},
    "mobile": {**_BASE, "project": {"name": "my-project", "kind": "mobile", "level": "L0", "environment": "development"}},
    "api": {**_BASE, "project": {"name": "my-project", "kind": "api", "level": "L0", "environment": "development"},
            "auth": dict(_ROLES), "routes": [dict(_HEALTH)]},
    "agent": {**_BASE, "project": {"name": "my-project", "kind": "agent", "level": "L1", "environment": "development"},
              "auth": dict(_ROLES), "routes": [dict(_HEALTH)], "tools": []},
    "rag": {**_BASE, "project": {"name": "my-project", "kind": "rag", "level": "L2", "environment": "development"},
            "auth": {**_ROLES, "tenant_key": "tenant_id"}, "routes": [dict(_HEALTH)],
            "rag": {"require_citations": True, "strict_leaks": True}},
    "saas": {**_BASE, "project": {"name": "my-project", "kind": "saas", "level": "L0", "environment": "development"},
             "auth": {**_ROLES, "tenant_key": "org_id"}, "routes": [dict(_HEALTH)]},
    "automation": {**_BASE, "project": {"name": "my-project", "kind": "automation", "level": "L0", "environment": "development"},
                   "auth": {"roles": ["operator", "admin"]}, "routes": [dict(_HEALTH)]},
}


def preset(kind: str, name: str = "my-project") -> dict:
    """A fresh copy of the preset for `kind`, with the project name set. KeyError for a kind that does not exist."""
    data = copy.deepcopy(PRESETS[kind])
    data["project"]["name"] = name
    return data
