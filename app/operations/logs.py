"""Structured logging: one JSON object per line, on stdout, with secrets scrubbed.

Every record carries `ts`, `level`, `logger`, `message` and, while a request is being served, its `request_id`.
The access log (logger `hermes.access`, event `http_request`) adds the fields an operator needs to answer
"what happened to this request": request_id, actor, principal, role, method, route, status_code, latency_ms,
client_ip, error_code.

Safety rules, each covered by a test:
  * a record is always ONE line (JSON escapes newlines), so a header or a name cannot forge a second log line;
  * anything shaped like an API key or a bearer token is replaced before the line leaves the process, even if some
    code path logged it by mistake;
  * a structured field whose NAME says it is a secret (password, token, authorization, api_key, cookie, ...) is
    replaced whatever its value looks like, so a secret with no recognisable shape is still not written, and so are
    `password=...` / `"token": "..."` fragments inside a message;
  * request bodies, query strings and raw paths are never logged by this module: the access log carries the route
    TEMPLATE (`/drafts/{draft_id}/approve`), not the URL.
"""
import json
import logging
import re
import sys
import threading
import traceback
from datetime import datetime, timezone
from typing import Callable, Iterable, Optional

from ..hardening import context

LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
FORMATS = ("json", "text")
ROOT_LOGGER = "hermes"

_REDACTIONS = (
    (re.compile(r"hpk_[A-Za-z0-9_\-]{8,}", re.IGNORECASE), "hpk_[REDACTED]"),       # case-insensitive: a value may have been upper-cased
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=\-]{8,}"), r"\1[REDACTED]"),
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}", re.IGNORECASE), "sk-ant-[REDACTED]"),
    (re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key|authorization)\b(\s*=\s*)[^\s&,;\"']{3,}"), r"\1\2[REDACTED]"),
    # JSON-shaped text; the optional backslashes are there because this runs on a line that is already JSON-escaped
    (re.compile(r"(?i)(\\?\"(?:password|passwd|secret|token|api[_-]?key|authorization)\\?\"\s*:\s*\\?\")[^\"\\]+(\\?\")"), r"\1[REDACTED]\2"),
)
_SENSITIVE_NAME = re.compile(r"(?i)(^|[_\-.])(password|passwd|secret|token|authorization|cookie|credentials?|api[_-]?key|private[_-]?key)s?($|[_\-.])")
_NOT_SECRET_NAMES = frozenset({"api_keys_file"})          # a path, logged in the effective configuration on purpose
_MAX_STACK = 8000
_MAX_MESSAGE = 4000
_RESERVED = ("ts", "level", "logger", "message")


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def scrub_fields(value, name: Optional[str] = None, depth: int = 0):
    """A structured value with every secret-NAMED entry replaced (recursively; deep structures are cut, not walked)."""
    if name and name not in _NOT_SECRET_NAMES and _SENSITIVE_NAME.search(name) and value not in (None, "", False, 0):
        return "[REDACTED]"
    if depth > 6:
        return "[TRUNCATED]"
    if isinstance(value, dict):
        return {k: scrub_fields(v, str(k), depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_fields(v, name, depth + 1) for v in value]
    return value


def _fields(record: logging.LogRecord) -> dict:
    return getattr(record, "fields", None) or {}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage()[:_MAX_MESSAGE],
        }
        event = getattr(record, "event", None)
        if event:
            payload["event"] = event
        fields = _fields(record)
        if "request_id" not in fields:
            rid = context.current_request_id()
            if rid:
                payload["request_id"] = rid
        for key, value in fields.items():                  # a field can add to the record but never overwrite ts/level/...
            payload.setdefault(key, scrub_fields(value, key))
        if record.exc_info and record.exc_info[0] is not None:
            etype, evalue, etb = record.exc_info
            payload["exception"] = {
                "type": etype.__name__,
                "message": str(evalue)[:500],
                "stack": "".join(traceback.format_exception(etype, evalue, etb))[-_MAX_STACK:],
            }
        # default=str: a field that is not JSON-serialisable must never make logging itself raise.
        return redact(json.dumps(payload, default=str, sort_keys=False, separators=(",", ":")))


class TextFormatter(logging.Formatter):
    """Human-readable, for a developer's terminal: `2026-.. INFO hermes.access http_request key=value ...`."""

    def format(self, record: logging.LogRecord) -> str:
        fields = dict(_fields(record))
        rid = context.current_request_id()
        if rid and "request_id" not in fields:
            fields["request_id"] = rid
        extras = " ".join(f"{k}={scrub_fields(v, k)}" for k, v in fields.items() if v is not None)
        line = (f"{datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec='seconds')} "
                f"{record.levelname} {record.name} {getattr(record, 'event', None) or record.getMessage()} {extras}").rstrip()
        if record.exc_info and record.exc_info[0] is not None:
            line += "\n" + "".join(traceback.format_exception(*record.exc_info))[-_MAX_STACK:]
        return redact(line)


class _StdoutHandler(logging.StreamHandler):
    """Looks sys.stdout up on every write instead of keeping the object it saw at start-up, so a test runner (or a
    supervisor) that swaps stdout never leaves this handler writing to a closed file."""

    def __init__(self):
        super().__init__(sys.stdout)

    @property
    def stream(self):
        return sys.stdout

    @stream.setter
    def stream(self, _value):
        pass


class LoggingHandle:
    """What configure_logging changed, so shutdown can put it back (the process may host several apps in tests)."""

    def __init__(self, undo: Callable[[], None]):
        self._undo = undo

    def restore(self) -> None:
        undo, self._undo = self._undo, lambda: None
        undo()


_LOCK = threading.Lock()
_INSTALLED: dict = {}      # logger name -> [(handler, level)] in install order; the last entry is the one in force
_ORIGINAL: dict = {}       # logger name -> (level, propagate) as they were before the first install


def configure_logging(level: str = "INFO", fmt: str = "json", *, stream=None,
                      loggers: Iterable[str] = (ROOT_LOGGER,)) -> LoggingHandle:
    """Send the application's logs to stdout (or `stream`) in the chosen format.

    Idempotent: a handler installed by an earlier call is replaced, never duplicated. While installed, the named
    loggers do not propagate, so a root handler somewhere else cannot print every line a second time. Calls nest:
    restoring the newest brings back the one before it, and restoring them in ANY order always ends with the loggers
    exactly as they were before the first call (the process may host several apps in tests).
    """
    if level.upper() not in LEVELS:
        raise ValueError(f"log level must be one of {LEVELS}, got {level!r}")
    if fmt not in FORMATS:
        raise ValueError(f"log format must be one of {FORMATS}, got {fmt!r}")
    handler: logging.Handler = logging.StreamHandler(stream) if stream is not None else _StdoutHandler()
    handler.setFormatter(JsonFormatter() if fmt == "json" else TextFormatter())
    handler._hermes_handler = True                                       # type: ignore[attr-defined]
    names = tuple(loggers)
    with _LOCK:
        for name in names:
            lg = logging.getLogger(name)
            stack = _INSTALLED.setdefault(name, [])
            if not stack:
                _ORIGINAL[name] = (lg.level, lg.propagate)
            for old in [h for h in lg.handlers if getattr(h, "_hermes_handler", False)]:
                lg.removeHandler(old)
            lg.addHandler(handler)
            lg.setLevel(level.upper())
            lg.propagate = False
            stack.append((handler, level.upper()))

    def undo():
        with _LOCK:
            for name in names:
                lg = logging.getLogger(name)
                stack = _INSTALLED.get(name, [])
                mine = next((entry for entry in stack if entry[0] is handler), None)
                if mine is None:
                    continue
                stack.remove(mine)
                lg.removeHandler(handler)
                if stack:                                                # whatever is now newest is in force again
                    previous, previous_level = stack[-1]
                    if previous not in lg.handlers:
                        lg.addHandler(previous)
                    lg.setLevel(previous_level)
                    lg.propagate = False
                else:
                    original_level, original_propagate = _ORIGINAL.pop(name, (logging.NOTSET, True))
                    lg.setLevel(original_level)
                    lg.propagate = original_propagate
    return LoggingHandle(undo)


def log_event(logger: logging.Logger, level: int, event: str, message: str = "", **fields) -> None:
    """Emit a structured record: `event` names what happened, `fields` are its data. Never raises."""
    try:
        logger.log(level, message or event, extra={"event": event, "fields": fields})
    except Exception:                                                    # noqa: BLE001 - logging must never break a request
        pass


def parse_line(line: str) -> Optional[dict]:
    """Test and tooling helper: one log line back into a dict (None if it is not JSON)."""
    try:
        value = json.loads(line)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None
