"""Route resolver for Starlette and FastAPI applications (needs the `asgi` extra).

The Shield asks one question about a request: which route template would the application serve this with? For a plain route
that is its path (`/orders/{order_id}`). A route that is not a plain endpoint (a mounted sub-application, a wrapper FastAPI
puts around a router included after start-up) answers `UNLISTED`: it has no policy entry, so the Shield refuses it. A route
added to the application after the policy was written is therefore denied, not served with authentication alone.
"""
from .asgi import UNLISTED


def starlette_resolver(app):
    from starlette.routing import Match

    def resolve(scope):
        for route in app.router.routes:
            match, _child = route.matches(scope)
            if match == Match.FULL:
                path = getattr(route, "path", None)
                if path and hasattr(route, "endpoint"):
                    return path
                return UNLISTED
        return None

    return resolve


def starlette_route_table(app) -> list:
    """[(method, template)] for every plain route of the application: what the policy table must cover (see testing.contract)."""
    out = []
    for route in app.router.routes:
        path = getattr(route, "path", None)
        if path and hasattr(route, "endpoint"):
            for method in sorted(getattr(route, "methods", None) or ()):
                out.append((method, path))
    return out


def policy_gaps(app, policy) -> tuple:
    """(routes with no policy entry, policy entries with no route). Both must be empty: the first is a route that the Shield would
    refuse (a mistake that shows up as a 403), the second a rule for something that no longer exists (a mistake that hides one).
    HEAD and OPTIONS are ignored: the Shield refuses them unless the policy lists them explicitly."""
    table = {(m, p) for m, p in starlette_route_table(app) if m not in ("HEAD", "OPTIONS")}
    without_policy = sorted(k for k in table if policy.get(*k) is None)
    without_route = sorted(k for k in policy.table if k not in table)
    return without_policy, without_route
