"""Liveness and readiness.

  GET /health/live   "is the process up?"  Always 200 while the event loop answers. It checks NOTHING else on purpose:
                     a supervisor that restarts on liveness must not restart a healthy process because the database is
                     busy, or the restart itself becomes the outage.
  GET /health/ready  "should traffic be sent here?"  200 only when every check below passes; otherwise 503.

Both are public (a load balancer has no API key), so the readiness body is deliberately thin: a status word and
ok/fail per check. Reasons (paths, exception text, versions) go to the server log, never into the response.
"""
import logging
import threading
import time
from typing import Callable, Tuple

from . import lifecycle as lc

log = logging.getLogger("hermes.health")

CHECKS = ("startup", "lifecycle", "database", "ops_store", "auth")


class ReadinessProbe:
    def __init__(self, *, lifecycle: lc.Lifecycle, database, ops, auth_required: bool, key_count: Callable[[], int],
                 startup_report: Callable[[], dict], cache_seconds: float = 1.0, clock=time.monotonic):
        self.lifecycle = lifecycle
        self.database = database
        self.ops = ops
        self.auth_required = auth_required
        self.key_count = key_count
        self.startup_report = startup_report
        self.cache_seconds = cache_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._cached = None                      # (expires_at, {check: (ok, reason)})
        self._last_ok = None                     # for logging only on a change, so a 5-second probe does not flood the log

    def _dependency_checks(self) -> dict:
        """The checks that touch disk. Cached for a second: a public endpoint must not be a way to hammer the database."""
        now = self._clock()
        with self._lock:
            if self._cached and now < self._cached[0]:
                return self._cached[1]
        results = {}
        results["database"] = self.database.ping()
        try:
            results["ops_store"] = (True, "ok") if self.ops.ping() else (False, "unavailable")
        except Exception:                                                       # noqa: BLE001 - a probe never raises
            results["ops_store"] = (False, "unavailable")
        results["auth"] = ((True, "ok") if (not self.auth_required or self.key_count() > 0)
                           else (False, "no_api_keys"))
        with self._lock:
            self._cached = (now + self.cache_seconds, results)
        return results

    def check(self) -> Tuple[int, dict]:
        state = self.lifecycle.state
        results = {"startup": (self.startup_report() is not None, "ok" if self.startup_report() is not None else "not_complete"),
                   "lifecycle": (state == lc.READY, state)}
        if state in (lc.DRAINING, lc.STOPPED):
            status_word = "draining"                                            # skip the disk checks: we are leaving
        else:
            results.update(self._dependency_checks())
            status_word = None
        ok = all(r[0] for r in results.values()) and status_word is None
        if status_word is None:
            status_word = "ready" if ok else ("starting" if state == lc.STARTING else "not_ready")
        body = {"status": status_word,
                "checks": {name: ("ok" if results[name][0] else "fail") for name in CHECKS if name in results}}
        report = self.startup_report()
        if ok and report and report.get("integrity") == "degraded":
            body["integrity"] = "degraded"                                      # started with HERMES_STARTUP_CHECKS=warn
        self._log_change(ok, status_word, results)
        return (200 if ok else 503), body

    def _log_change(self, ok: bool, status_word: str, results: dict) -> None:
        if self._last_ok is ok:
            return
        self._last_ok = ok
        failing = {name: reason for name, (good, reason) in results.items() if not good}
        level = logging.INFO if ok else logging.WARNING
        log.log(level, "readiness is %s", status_word,
                extra={"event": "readiness_changed", "fields": {"status": status_word, "failing": failing}})
