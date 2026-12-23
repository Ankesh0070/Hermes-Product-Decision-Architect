"""The one SDK client a live run uses, or a refusal to build it. The only module that imports the provider SDK, and only here.

No key is taken, read or printed: the SDK finds the user's own credential. A refusal is in fixed words and never repeats a value
from the environment.
"""
from typing import Any, Mapping

OPT_IN = "HERMES_LIVE_EVAL"
ENDPOINT = "https://api.anthropic.com"


class Refused(Exception):
    """Why no live run may start."""


def check_environment(environ: Mapping) -> None:
    if environ.get(OPT_IN) != "1":
        raise Refused(f"set {OPT_IN}=1 to allow a run that calls the real API and costs money")
    if "CI" in environ or "GITHUB_ACTIONS" in environ:
        raise Refused("a live run never happens in CI")
    if "ANTHROPIC_LOG" in environ:
        raise Refused("ANTHROPIC_LOG is set: the SDK would log request bodies, and possibly credentials. Unset it")
    if "ANTHROPIC_BASE_URL" in environ:
        raise Refused("ANTHROPIC_BASE_URL is set: the credential and the data would be sent there. Unset it")


def build_client(environ: Mapping, *, timeout_s: float, sdk: Any = None) -> Any:
    """`sdk`: the provider module; a test passes its own. The SDK's retries are off: they would multiply the loop's."""
    check_environment(environ)
    if sdk is None:
        try:
            import anthropic as sdk
        except ImportError:
            raise Refused("the anthropic SDK is not installed (pip install anthropic)") from None
    try:
        client = sdk.Anthropic(max_retries=0, timeout=timeout_s)
        where = str(client.base_url).rstrip("/")
    except Exception:                                        # noqa: BLE001 - its message may quote configuration
        raise Refused("the SDK could not build a client") from None
    if where != ENDPOINT:
        raise Refused("the SDK would send requests somewhere other than the Claude API (a sign-in profile can set that)")
    return client
