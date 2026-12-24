"""`HttpsClient`: the only module of the package that opens a connection. Standard library only.

The address comes from the provider profile and nothing else: no setting and no environment variable changes where the key
goes. `http.client` follows no redirect and reads no proxy variable. The key is handed in by the caller, goes into one header,
and is in no error, no `repr` and no log. The body of an error reply is never read.

A timeout applies to each network operation, not to the whole call.
"""
import http.client
import json
import math
import ssl
from typing import Any, Callable
from urllib.parse import urlsplit

from .errors import ModelCallFailed, kind_for_status
from .profiles import GEMINI, GROQ, Profile

MAX_RESPONSE_BYTES = 2_000_000
MAX_KEY_CHARS = 512
MAX_TIMEOUT_S = 600.0


def _context() -> ssl.SSLContext:
    """Certificates and host names are checked against the system's authorities. Built here rather than with
    `create_default_context`, which writes the session secrets to a file when SSLKEYLOGFILE is set."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    return context


def _refuse_constant(_word: str):
    raise ValueError("not JSON")                             # NaN, Infinity


class HttpsClient:
    """`create(request) -> dict` against one provider. `connect` takes `http.client.HTTPSConnection`'s arguments: a test
    hands in its own."""

    def __init__(self, profile: Profile, api_key: str, *, timeout_s: float = 30.0,
                 connect: Callable[..., Any] = http.client.HTTPSConnection):
        if profile not in (GROQ, GEMINI):                    # a made-up profile could name any address
            raise ValueError("profile is GROQ or GEMINI")
        # checked here because http.client quotes a header it refuses, key and all
        if not (isinstance(api_key, str) and 0 < len(api_key) <= MAX_KEY_CHARS and all("!" <= c <= "~" for c in api_key)):
            raise ValueError("the key is not a plain token")
        if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s)
                or not 0 < timeout_s <= MAX_TIMEOUT_S):
            raise ValueError(f"timeout_s must be above 0 and at most {MAX_TIMEOUT_S}")
        address = urlsplit(profile.endpoint)
        self.profile, self.timeout_s = profile, timeout_s
        self._host, self._path, self._key, self._connect = address.hostname, address.path, api_key, connect

    def __repr__(self) -> str:
        return f"HttpsClient({self.profile.name})"

    def create(self, request: dict) -> dict:
        kind, data = "", b""
        try:
            body = json.dumps(request, allow_nan=False).encode("ascii")     # everything beyond ASCII is escaped
        except (TypeError, ValueError, RecursionError):
            kind = "invalid_request"
        if not kind:
            kind, data = self._exchange(body)
        if not kind:
            try:
                reply = json.loads(data, parse_constant=_refuse_constant)
                if not isinstance(reply, dict):
                    kind = "bad_response"
            except (ValueError, RecursionError):
                kind = "bad_response"
        if kind:                                             # raised out here, so no error that quotes data is chained
            raise ModelCallFailed(kind)
        return reply

    def _exchange(self, body: bytes) -> tuple:
        """("", the body of a 200 reply), or (a kind, b"")."""
        connection = None
        try:
            connection = self._connect(self._host, timeout=self.timeout_s, context=_context())
            connection.set_debuglevel(0)                     # above 0 it prints the headers, and so the key
            connection.request("POST", self._path, body=body,
                               headers={"Authorization": "Bearer " + self._key, "Content-Type": "application/json",
                                        "Accept": "application/json", "User-Agent": "hermes-chat-adapter"})
            response = connection.getresponse()
            if response.status != 200:
                return kind_for_status(response.status), b""
            data = response.read(MAX_RESPONSE_BYTES + 1)
        except TimeoutError:
            return "timeout", b""
        except (OSError, http.client.HTTPException):
            return "connection", b""
        except Exception:                                    # noqa: BLE001 - whatever it was, its text goes no further
            return "unknown", b""
        finally:
            if connection is not None:
                connection.close()
        if len(data) > MAX_RESPONSE_BYTES:
            return "bad_response", b""
        return "", data
