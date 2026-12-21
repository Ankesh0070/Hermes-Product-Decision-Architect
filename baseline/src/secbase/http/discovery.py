"""Which paths look like endpoint discovery.

What a prober asks for: hidden files, admin and debug consoles, configuration, prompts and tools, documentation and schema,
source maps and backups, path traversal. A signed-in caller asking for such a path that is not a route is recorded
(ROUTE_PROBE). Any other path that is not a route (a typo, a stale URL) is only counted against the probing allowance: a
plain 404 on a read is not an incident.
"""
import re

_DISCOVERY = re.compile(
    r"(?i)(?:^|/)(?:\.|admin|administrator|debug|internal|private|config|configuration|settings|console|actuator|swagger|openapi|redoc"
    r"|docs|graphql|shell|exec|eval|cmd|command|tools?|prompts?|policy|policies|rules|secrets?|keys?|env|backups?|dump|phpmyadmin"
    r"|wp-[a-z]+|server-status|v\d+/(?:messages|tools|chat|completions))(?:/|$|\.)"
    r"|\.(?:env|git|map|bak|sql|ini|ya?ml|conf|log|php|aspx?|jsp|cgi|pem|key)(?:/|$)|\.\.|%2e%2e|passwd|/etc/")


def looks_like_discovery(path: str) -> bool:
    return bool(_DISCOVERY.search(path or ""))
