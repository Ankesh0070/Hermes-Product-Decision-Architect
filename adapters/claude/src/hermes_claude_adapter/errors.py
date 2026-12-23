"""The one exception the adapter raises: a fixed word, never the provider's text."""

KINDS = ("timeout", "connection", "rate_limited", "overloaded", "server", "auth", "billing", "invalid_request", "bad_response",
         "bad_transcript", "unknown")


class ModelCallFailed(Exception):
    def __init__(self, kind: str):
        self.kind = kind if kind in KINDS else "unknown"
        super().__init__(self.kind)


_BY_STATUS = {429: "rate_limited", 529: "overloaded", 401: "auth", 403: "auth", 402: "billing", 400: "invalid_request",
              404: "invalid_request", 413: "invalid_request"}


def classify(exc: BaseException) -> str:
    """The kind of a failed call, from the class names and `status_code` an SDK error carries. Nothing else of it is read."""
    names = {cls.__name__ for cls in type(exc).__mro__}
    if names & {"APITimeoutError", "TimeoutError"}:          # before connection: a timeout is a kind of connection error there
        return "timeout"
    if names & {"APIConnectionError", "ConnectionError"}:
        return "connection"
    try:
        status = getattr(exc, "status_code", None)
    except Exception:                                        # noqa: BLE001 - a broken error object tells nothing
        return "unknown"
    if type(status) is not int:
        return "unknown"
    if status in _BY_STATUS:
        return _BY_STATUS[status]
    return "server" if 500 <= status <= 599 else "unknown"
