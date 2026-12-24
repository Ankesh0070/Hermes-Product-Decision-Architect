"""The one exception the adapter raises: a fixed word, never the provider's text."""

KINDS = ("timeout", "connection", "rate_limited", "overloaded", "server", "auth", "billing", "invalid_request", "bad_response",
         "bad_transcript", "unknown")


class ModelCallFailed(Exception):
    def __init__(self, kind: str):
        self.kind = kind if kind in KINDS else "unknown"
        super().__init__(self.kind)


_BY_STATUS = {408: "timeout", 504: "timeout", 401: "auth", 403: "auth", 402: "billing", 400: "invalid_request",
              404: "invalid_request", 413: "invalid_request", 422: "invalid_request", 429: "rate_limited", 498: "overloaded",
              503: "overloaded"}


def classify(exc: BaseException) -> str:
    """The kind of a failed call, from the class names and `status_code` a client's error carries. Nothing else of it is read."""
    if isinstance(exc, ModelCallFailed):                     # a client may say itself, in the same fixed words
        return exc.kind
    names = {cls.__name__ for cls in type(exc).__mro__}
    if names & {"APITimeoutError", "TimeoutError"}:          # before connection: a timeout can be a kind of connection error
        return "timeout"
    if names & {"APIConnectionError", "ConnectionError"}:
        return "connection"
    try:
        status = getattr(exc, "status_code", None)
    except Exception:                                        # noqa: BLE001 - a broken error object tells nothing
        return "unknown"
    return kind_for_status(status)


def kind_for_status(status: object) -> str:
    """The kind of an HTTP status that is not a success."""
    if type(status) is not int:
        return "unknown"
    if status in _BY_STATUS:
        return _BY_STATUS[status]
    if 300 <= status <= 399:                                 # a redirect is never followed, so nothing was reached
        return "connection"
    return "server" if 500 <= status <= 599 else "unknown"
