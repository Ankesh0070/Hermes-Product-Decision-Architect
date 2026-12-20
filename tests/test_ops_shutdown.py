"""Graceful shutdown: drain, refuse new writes, let running requests finish, close the databases, stay honest."""
import asyncio
import logging
import signal
import threading

import httpx
import pytest

from app.hardening import policy
from app.operations import lifecycle as lc
from app.operations.lifecycle import Lifecycle
from ops_support import OpsEnv
from hardening_support import Env

MAIN_THREAD_SIGNALS = pytest.mark.skipif(threading.current_thread() is not threading.main_thread(),
                                         reason="signal handlers can only be installed from the main thread")


class Collector(logging.Handler):
    """Collects the application's structured records directly, independent of how logging is (re)configured around it."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def events(self, name=None):
        out = [(r.event, getattr(r, "fields", {}), r) for r in self.records if getattr(r, "event", None)]
        return [e for e in out if name is None or e[0] == name]

    def __enter__(self):
        logging.getLogger("hermes").addHandler(self)
        return self

    def __exit__(self, *exc):
        logging.getLogger("hermes").removeHandler(self)


# ======================= the clock-free parts of the state machine =======================
def test_in_flight_counting_never_goes_negative():
    life = Lifecycle()
    life.enter(); life.enter()
    assert life.in_flight == 2
    life.leave(); life.leave(); life.leave()                            # a stray extra leave must not corrupt the count
    assert life.in_flight == 0


def test_wait_idle_returns_at_once_when_nothing_is_running():
    assert asyncio.run(Lifecycle().wait_idle(5)) is True


def test_wait_idle_gives_up_after_the_grace_period_when_something_never_finishes():
    ticks = iter(range(0, 1000))
    life = Lifecycle(clock=lambda: float(next(ticks)))                  # a fake clock: no real waiting
    life.enter()
    assert asyncio.run(life.wait_idle(3, poll=0)) is False
    assert life.in_flight == 1


def test_wait_idle_returns_true_as_soon_as_the_last_request_finishes():
    async def scenario():
        life = Lifecycle()
        life.enter()
        asyncio.get_running_loop().call_later(0.1, life.leave)
        return await life.wait_idle(5)
    assert asyncio.run(scenario()) is True


def test_a_zero_grace_period_does_not_wait_at_all():
    life = Lifecycle()
    life.enter()
    assert asyncio.run(life.wait_idle(0)) is False


# ======================= refusing new writes while draining =======================
@pytest.fixture
def env():
    return Env()


def drain(env):
    env.app.state.lifecycle.mark_ready()
    env.app.state.lifecycle.begin_drain("test")


def test_every_mutating_method_is_refused_with_a_retryable_503_while_draining(env):
    drain(env)
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        r = env.request(method, "/products", "approver")
        assert r.status_code == 503, method
        body = r.json()["error"]
        assert body["code"] == "SERVICE_UNAVAILABLE" and body["request_id"] == r.headers["X-Request-ID"]
        assert r.headers["Retry-After"] == "5" and r.headers["Connection"] == "close"


def test_nothing_is_written_when_a_write_is_refused_during_drain(env):
    before = env.get("/products", "viewer").json()
    drain(env)
    r = env.post("/products", "approver", json=env.product_body("Too late"))
    assert r.status_code == 503
    assert env.get("/products", "viewer").json() == before
    assert env.conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0


def test_reads_keep_working_while_draining_and_liveness_stays_green(env):
    pid = env.make_product()
    drain(env)
    for method, path in (("GET", f"/products/{pid}/decision"), ("GET", "/products"), ("GET", "/health/live"),
                         ("HEAD", "/health/live"), ("OPTIONS", "/products")):
        r = env.request(method, path, "viewer")
        assert r.status_code != 503, (method, path, r.status_code)
    assert env.get("/health/live").json() == {"status": "alive"}


def test_a_refused_write_is_expected_behaviour_not_a_security_event(env):
    drain(env)
    for _ in range(3):
        env.post("/products", "approver", json=env.product_body())
    assert env.events() == []                                           # nothing in the security log
    metrics = env.app.state.metrics
    assert metrics.counter_value("hermes_http_requests_total", {"method": "POST", "route": "(draining)", "status": 503}) == 3
    assert metrics.counter_value("hermes_http_errors_total", {"error_code": "SERVICE_UNAVAILABLE", "status": 503}) == 3
    assert metrics.counter_total("hermes_security_events_total") == 0


def test_a_refused_write_is_logged_as_a_warning_with_the_draining_route():
    env = Env()
    drain(env)
    with Collector() as logs:
        env.post("/products", "approver", json=env.product_body())
    access = [f for e, f, r in logs.events("http_request")][0]
    assert access["route"] == "(draining)" and access["status_code"] == 503 and access["error_code"] == "SERVICE_UNAVAILABLE"
    assert [r.levelno for e, f, r in logs.events("http_request")] == [logging.WARNING]   # not ERROR: nobody should be paged


def test_the_refusal_comes_before_authentication_so_it_reveals_nothing(env):
    drain(env)
    anonymous = env.post("/products", json=env.product_body())
    assert anonymous.status_code == 503 and anonymous.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


def test_a_request_that_started_before_the_drain_runs_to_completion():
    env = Env()
    life = env.app.state.lifecycle
    life.mark_ready()
    gate = {}

    async def slow():
        await gate["release"].wait()
        return {"done": True}

    env.app.add_api_route("/slow", slow, methods=["POST"])
    policy.ROUTE_POLICY[("POST", "/slow")] = policy.PUBLIC

    async def scenario():
        gate["release"] = asyncio.Event()
        transport = httpx.ASGITransport(app=env.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            running = asyncio.create_task(client.post("/slow"))
            for _ in range(200):                                        # wait until the server is really inside the handler
                if life.in_flight == 1:
                    break
                await asyncio.sleep(0.01)
            assert life.in_flight == 1
            life.begin_drain("test")
            refused = await client.post("/slow")                        # arrives after the drain began
            still_running = not running.done()
            gate["release"].set()
            finished = await running
            idle = await life.wait_idle(2)
            return refused, still_running, finished, idle

    try:
        refused, still_running, finished, idle = asyncio.run(scenario())
    finally:
        del policy.ROUTE_POLICY[("POST", "/slow")]
    assert refused.status_code == 503 and still_running is True
    assert finished.status_code == 200 and finished.json() == {"done": True}     # the in-flight write was NOT cut off
    assert idle is True and life.in_flight == 0


# ======================= the lifespan: ordered, bounded, complete =======================
def test_a_normal_start_and_stop_logs_the_whole_sequence_in_order(tmp_path):
    env = OpsEnv(tmp_path / "svc")
    with Collector() as logs:
        with env.client:
            assert env.app.state.lifecycle.state == lc.READY
            env.get("/me", "viewer")
    names = [e for e, f, r in logs.events() if e in ("startup_complete", "drain_started", "shutdown_complete")]
    assert names == ["startup_complete", "drain_started", "shutdown_complete"]
    assert env.app.state.lifecycle.state == lc.STOPPED
    complete = logs.events("startup_complete")[0][1]
    assert complete["schema_version"] == 2 and complete["integrity"] == "ok" and complete["auth_mode"] == "enforced"


def test_the_databases_are_closed_after_shutdown(tmp_path):
    env = OpsEnv(tmp_path / "svc")
    with env.client:
        env.app.state.database.connection()                             # make sure there IS a shared connection to close
        env.get("/products")                                            # and a security event so the ops store is open
        assert env.app.state.database._conn is not None and env.ops._conn is not None
    assert env.app.state.database._conn is None and env.ops._conn is None


def test_after_shutdown_the_process_says_it_is_not_ready_but_not_dead(tmp_path):
    env = OpsEnv(tmp_path / "svc")
    with env.client:
        pass
    assert env.client.get("/health/ready").status_code == 503
    assert env.client.get("/health/live").status_code == 200


def test_running_requests_at_shutdown_are_waited_for_then_the_grace_period_ends_the_wait(tmp_path):
    env = OpsEnv(tmp_path / "svc", shutdown_grace_seconds=0)
    stuck = env.app.state.lifecycle
    with Collector() as logs:
        with env.client:
            stuck.enter()                                               # a request that never finishes
        stuck.leave()
    expired = logs.events("shutdown_grace_expired")
    assert len(expired) == 1 and expired[0][1] == {"in_flight": 1, "grace_seconds": 0}
    assert expired[0][2].levelno == logging.WARNING
    assert [e for e, f, r in logs.events() if e == "shutdown_complete"] == ["shutdown_complete"]     # and it still finished


def test_no_grace_warning_when_everything_finished_in_time(tmp_path):
    env = OpsEnv(tmp_path / "svc")
    with Collector() as logs:
        with env.client:
            env.get("/me", "viewer")
    assert logs.events("shutdown_grace_expired") == []


def test_shutdown_waits_for_a_running_request_inside_the_real_lifespan():
    env = Env()
    life = env.app.state.lifecycle
    gate = {}

    async def slow():
        await gate["release"].wait()
        return {"done": True}

    env.app.add_api_route("/slow", slow, methods=["POST"])
    policy.ROUTE_POLICY[("POST", "/slow")] = policy.PUBLIC

    async def scenario():
        gate["release"] = asyncio.Event()
        transport = httpx.ASGITransport(app=env.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            async with env.app.router.lifespan_context(env.app):
                running = asyncio.create_task(client.post("/slow"))
                for _ in range(200):
                    if life.in_flight == 1:
                        break
                    await asyncio.sleep(0.01)
                assert life.in_flight == 1
                asyncio.get_running_loop().call_later(0.3, gate["release"].set)
            # leaving the lifespan block is the shutdown: it must have waited for the request
            return life.state, life.in_flight, running.done(), (await running).status_code

    try:
        state, in_flight, was_done, status = asyncio.run(scenario())
    finally:
        del policy.ROUTE_POLICY[("POST", "/slow")]
    assert state == lc.STOPPED and in_flight == 0 and was_done is True and status == 200


# ======================= signals =======================
@pytest.fixture
def recorded_previous():
    """Stand in for uvicorn's own handlers, so a test signal never reaches pytest's default handlers."""
    calls, saved = [], {}
    names = [n for n in ("SIGTERM", "SIGINT") if hasattr(signal, n)]
    for name in names:
        signum = getattr(signal, name)
        saved[signum] = signal.getsignal(signum)
        signal.signal(signum, lambda s, f, calls=calls: calls.append(s))
    yield calls
    for signum, handler in saved.items():
        signal.signal(signum, handler)


@MAIN_THREAD_SIGNALS
def test_a_signal_flips_to_draining_then_hands_the_signal_on(recorded_previous):
    life = Lifecycle()
    life.mark_ready()
    restore = life.install_signal_handlers([signal.SIGTERM])
    try:
        signal.raise_signal(signal.SIGTERM)
        assert life.state == lc.DRAINING and life.drain_reason == "signal SIGTERM"
        assert recorded_previous == [signal.SIGTERM]                    # the server's own handler still ran, once
    finally:
        restore()


@MAIN_THREAD_SIGNALS
def test_restore_puts_the_previous_handlers_back_and_is_safe_to_call_twice(recorded_previous):
    before = signal.getsignal(signal.SIGTERM)
    life = Lifecycle()
    restore = life.install_signal_handlers([signal.SIGTERM])
    assert signal.getsignal(signal.SIGTERM) is not before
    restore(); restore()
    assert signal.getsignal(signal.SIGTERM) is before


@MAIN_THREAD_SIGNALS
def test_restore_does_not_trample_a_handler_someone_installed_after_us(recorded_previous):
    life = Lifecycle()
    restore = life.install_signal_handlers([signal.SIGTERM])
    theirs = lambda s, f: None                                          # noqa: E731
    signal.signal(signal.SIGTERM, theirs)
    restore()
    assert signal.getsignal(signal.SIGTERM) is theirs


@MAIN_THREAD_SIGNALS
def test_a_second_signal_while_draining_is_harmless(recorded_previous):
    life = Lifecycle()
    life.mark_ready()
    restore = life.install_signal_handlers([signal.SIGTERM])
    try:
        signal.raise_signal(signal.SIGTERM)
        signal.raise_signal(signal.SIGTERM)
        assert life.state == lc.DRAINING and recorded_previous == [signal.SIGTERM, signal.SIGTERM]
    finally:
        restore()


def test_outside_the_main_thread_installing_handlers_quietly_does_nothing():
    results = {}

    def worker():
        before = signal.getsignal(signal.SIGTERM)
        restore = Lifecycle().install_signal_handlers([signal.SIGTERM])
        results["unchanged"] = signal.getsignal(signal.SIGTERM) is before
        restore()
        results["ok"] = True

    t = threading.Thread(target=worker)
    t.start(); t.join()
    assert results == {"unchanged": True, "ok": True}


@MAIN_THREAD_SIGNALS
def test_the_real_lifespan_installs_the_handlers_and_a_signal_drains_the_server(recorded_previous):
    """Run the lifespan on the main thread (as uvicorn does) and send SIGTERM: readiness must fail at once."""
    env = Env()
    original = signal.getsignal(signal.SIGTERM)

    async def scenario():
        transport = httpx.ASGITransport(app=env.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            async with env.app.router.lifespan_context(env.app):
                installed = signal.getsignal(signal.SIGTERM) is not original
                before = (await client.get("/health/ready")).status_code
                signal.raise_signal(signal.SIGTERM)
                await asyncio.sleep(0.05)
                after = await client.get("/health/ready")
                live = (await client.get("/health/live")).status_code
            return installed, before, after, live

    installed, before, after, live = asyncio.run(scenario())
    assert installed is True and before == 200
    assert after.status_code == 503 and after.json()["status"] == "draining" and live == 200
    assert signal.getsignal(signal.SIGTERM) is original                 # the lifespan gave the handler back on the way out
    assert recorded_previous == [signal.SIGTERM]                        # and the server's handler was told, exactly once
