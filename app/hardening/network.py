"""Where a request really came from, and whether it arrived over TLS: the reverse-proxy trust rules.

Hermes does not terminate TLS; a reverse proxy does (docs/DEPLOYMENT.md). That makes two headers interesting, and both
are attacker-controlled unless the request provably came through the proxy:

    X-Forwarded-For    the client's address (used for the failed-login throttle and the logs)
    X-Forwarded-Proto  the scheme the client used (used by HERMES_REQUIRE_HTTPS)

So they are believed ONLY when the socket peer is one of HERMES_TRUSTED_PROXIES. From anybody else they are ignored:
a client cannot choose its own address (to dodge the throttle or to frame someone else) by sending a header.

X-Forwarded-For is read from the right: each proxy appends the address it saw, so the entries on the right were written
by infrastructure and the ones on the left by the client. We walk right to left past our own trusted proxies and stop at
the first address that is not one: that is the client. Anything the client prepended is to the left of it and never read.
"""
import ipaddress
from typing import Optional, Sequence

_BLANK = ("", "unknown")


def _addr(text: Optional[str]):
    """An ip_address, or None. IPv4-mapped IPv6 (::ffff:10.0.0.5, what a dual-stack listener reports) is the IPv4 address."""
    try:
        value = ipaddress.ip_address((text or "").strip().strip("[]"))
    except ValueError:
        return None
    return value.ipv4_mapped if value.version == 6 and value.ipv4_mapped else value


class ProxyTrust:
    def __init__(self, networks: Sequence[str] = ()):
        self.networks = tuple(ipaddress.ip_network(n, strict=False) for n in networks)

    def __bool__(self) -> bool:
        return bool(self.networks)

    def trusts(self, address: Optional[str]) -> bool:
        value = _addr(address)
        return value is not None and any(value in net for net in self.networks)

    def client_ip(self, peer: str, forwarded_for: Optional[str]) -> str:
        """The address to record for this request: the forwarded client if the peer is a trusted proxy, else the peer."""
        if not self.trusts(peer) or not forwarded_for:
            return peer
        hops = [h.strip() for h in forwarded_for.split(",") if h.strip()]
        for hop in reversed(hops):
            value = _addr(hop)
            if value is None:
                return peer                          # a malformed entry from the proxy chain: believe none of it
            if not any(value in net for net in self.networks):
                return str(value)
        first = _addr(hops[0]) if hops else None     # every hop is one of ours: an internal caller; the leftmost is it
        return str(first) if first is not None else peer

    def says_cleartext(self, peer: str, forwarded_proto: Optional[str]) -> bool:
        """True when a TRUSTED proxy reports (any hop of) the connection as plain http. A missing header says nothing:
        a direct connection (the console on the same host, a probe) has none, and HERMES_REQUIRE_HTTPS does not pretend
        to police it (bind the API to loopback or firewall it so the proxy is the only way in)."""
        if not self.trusts(peer) or not forwarded_proto:
            return False
        values = [v.strip().lower() for v in forwarded_proto.split(",") if v.strip()]
        return any(v != "https" for v in values)
