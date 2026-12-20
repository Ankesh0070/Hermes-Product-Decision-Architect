"""Process lifecycle and graceful shutdown.

    STARTING --(start-up checks pass)--> READY --(SIGTERM / SIGINT / shutdown)--> DRAINING --> STOPPED

What each state means to the outside world:

  STARTING   /health/ready answers 503 "starting"; nothing is served yet.
  READY      normal service.
  DRAINING   /health/ready answers 503 "draining" at once, so a load balancer stops sending traffic while requests that
             are already running finish. New requests that would CHANGE data are refused with 503 + Retry-After
             (a write started now might be cut off half way); reads are still answered. /health/live stays 200:
             the process is healthy, it is just leaving, and a supervisor must not kill it early.
  STOPPED    the in-flight count reached zero (or the grace period ran out), the databases are closed.

The ASGI server (uvicorn) already stops accepting connections and waits for running requests before it ends the
application's lifespan. This class adds what the server does not know about: the readiness flip the moment the signal
arrives, the refusal of new writes, an accurate in-flight count, and a bounded wait before the databases are closed.
"""
import asyncio
import logging
import os
import signal
import threading
import time
from typing import Callable, List, Optional

log = logging.getLogger("hermes.lifecycle")

STARTING, READY, DRAINING, STOPPED = "starting", "ready", "draining", "stopped"


class Lifecycle:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._state = STARTING
        self._in_flight = 0
        self.drain_reason: Optional[str] = None
        self.drain_started: Optional[float] = None

    # ---- state ----
    @property
    def state(self) -> str:
        return self._state

    @property
    def draining(self) -> bool:
        return self._state in (DRAINING, STOPPED)

    def mark_ready(self) -> None:
        with self._lock:
            if self._state == STARTING:
                self._state = READY

    def begin_drain(self, reason: str = "shutdown") -> bool:
        """Idempotent and safe to call from a signal handler. Returns True only for the call that started the drain."""
        with self._lock:
            if self._state in (DRAINING, STOPPED):
                return False
            self._state = DRAINING
            self.drain_reason = reason
            self.drain_started = self._clock()
        log.warning("draining: no new writes, readiness is now failing (reason: %s)", reason,
                    extra={"event": "drain_started", "fields": {"reason": reason, "in_flight": self.in_flight}})
        return True

    def mark_stopped(self) -> None:
        with self._lock:
            self._state = STOPPED

    # ---- in-flight accounting ----
    @property
    def in_flight(self) -> int:
        return self._in_flight

    def enter(self) -> None:
        with self._lock:
            self._in_flight += 1

    def leave(self) -> None:
        with self._lock:
            self._in_flight = max(0, self._in_flight - 1)

    async def wait_idle(self, timeout: float, poll: float = 0.05) -> bool:
        """Wait until no request is running. True if it got there, False if `timeout` seconds ran out first."""
        deadline = self._clock() + max(0.0, timeout)
        while self._in_flight > 0:
            if self._clock() >= deadline:
                return False
            await asyncio.sleep(poll)
        return True

    # ---- signals ----
    def install_signal_handlers(self, signals: Optional[List[int]] = None) -> Callable[[], None]:
        """Flip to DRAINING the instant SIGTERM or SIGINT arrives, then hand the signal on to whoever had it before
        (uvicorn), so the server still shuts down exactly as it would have. Only the main thread may install signal
        handlers; anywhere else (a test runner thread, an embedded server) this quietly does nothing.
        Returns a function that puts the previous handlers back."""
        wanted = signals or [signal.SIGTERM, signal.SIGINT]
        installed = []
        for signum in wanted:
            try:
                previous = signal.getsignal(signum)

                def handler(received, frame, previous=previous):
                    self.begin_drain(f"signal {signal.Signals(received).name}")
                    if callable(previous):
                        previous(received, frame)
                    elif previous == signal.SIG_DFL:                      # nobody else was listening: behave as the default would
                        signal.signal(received, signal.SIG_DFL)
                        os.kill(os.getpid(), received)

                signal.signal(signum, handler)
                installed.append((signum, previous, handler))
            except (ValueError, OSError, RuntimeError):
                continue

        def restore():
            for signum, previous, handler in installed:
                try:
                    if signal.getsignal(signum) is handler:               # do not trample a handler someone installed after us
                        signal.signal(signum, previous if previous is not None else signal.SIG_DFL)
                except (ValueError, OSError):
                    pass
        return restore
