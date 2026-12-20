"""End to end over real sockets: a real uvicorn server (in a thread) and real server PROCESSES (subprocess).

The other operations tests drive the app in-process. These start the thing the way production does and talk to it over
HTTP, so they cover what in-process tests cannot: the server really binds a port, start-up refusal really means "no
process, no port", a real signal really drains the server, and a backup taken from a live server really restores.
"""
import copy
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx
import pytest
import uvicorn

from app.api import create_app
from app.db import SCHEMA_VERSION
from app.hardening.auth import generate_key, hash_key
from app.hardening.settings import Settings
from app.operations.backup import create_backup, restore_backup, verify_backup
from conftest import DECISION
from hardening_support import ACTORS, ROLES
from ops_support import LogCapture, tamper_with_history
from test_evidence_validation import DRAFT, GOOD

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------------------------------------------
def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_keys(folder: Path) -> dict:
    """A key file on disk (digests only, like production) plus the raw keys for the test to use."""
    folder.mkdir(parents=True, exist_ok=True)
    keys = {role: generate_key() for role in ROLES}
    entries = [{"id": f"{r}-1", "actor": ACTORS[r], "role": r, "sha256": hash_key(k)} for r, k in keys.items()]
    (folder / "api_keys.json").write_text(json.dumps({"keys": entries}), encoding="utf-8")
    return keys


def server_env(folder: Path, port: int) -> dict:
    """The environment a production deployment would set: nothing relaxed."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("HERMES_")}
    env.update({"HERMES_API_KEYS_FILE": str(folder / "api_keys.json"), "HERMES_DB_PATH": str(folder / "hermes.db"),
                "HERMES_BACKUP_DIR": str(folder / "backups"), "HERMES_REQUIRE_IDEMPOTENCY_KEY": "true",
                "HERMES_SHUTDOWN_GRACE_SECONDS": "5", "PYTHONUNBUFFERED": "1", "PYTHONPATH": str(REPO_ROOT)})
    return env


class LiveServer:
    """The real application served by a real uvicorn server on a real socket, started like production: settings from the
    environment, keys from a file, auth enforced, idempotency required, NO test overrides of any dependency."""

    def __init__(self, folder: Path, keys: dict):
        self.folder, self.keys = folder, keys
        env = server_env(folder, 0)
        self.settings = Settings.from_env(env).validate()
        assert (self.settings.env, self.settings.auth_mode, self.settings.require_idempotency_key) == ("production", "enforced", True)
        self.app = create_app(self.settings)
        config = uvicorn.Config(self.app, host="127.0.0.1", port=0, log_config=None, access_log=False, lifespan="on",
                                server_header=False, timeout_graceful_shutdown=5)
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.client = None

    def start(self):
        self.thread.start()
        deadline = time.monotonic() + 20
        while not self.server.started:
            if not self.thread.is_alive() or time.monotonic() > deadline:
                raise AssertionError("the server did not start")
            time.sleep(0.02)
        port = self.server.servers[0].sockets[0].getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"
        self.client = httpx.Client(base_url=self.base, timeout=10)
        return self

    def stop(self):
        if self.client:
            self.client.close()
        self.server.should_exit = True
        self.thread.join(20)
        assert not self.thread.is_alive(), "the server did not stop"

    # ---- requests ----
    def call(self, method, path, role=None, json_body=None, headers=None, **params):
        h = {"Authorization": f"Bearer {self.keys[role]}"} if role else {}
        if method == "POST":
            h["Idempotency-Key"] = uuid.uuid4().hex
        h.update(headers or {})
        return self.client.request(method, path, headers=h, json=json_body, params=params or None)

    def ok(self, method, path, role, json_body=None, **params):
        r = self.call(method, path, role, json_body, **params)
        assert r.status_code < 300, f"{method} {path} as {role}: {r.status_code} {r.text}"
        return r

    def approve_new_version(self, pid: int, version: int) -> httpx.Response:
        draft = self.ok("POST", f"/products/{pid}/drafts", "analyst", {**copy.deepcopy(DRAFT), "author": ACTORS["analyst"]}).json()["id"]
        self.ok("POST", f"/drafts/{draft}/evidence", "analyst", copy.deepcopy(GOOD))
        return self.ok("POST", f"/drafts/{draft}/approve", "approver", {"approver": ACTORS["approver"], "confirm": f"APPROVE v{version}"})


@pytest.fixture
def live(tmp_path):
    keys = make_keys(tmp_path / "svc")
    server = LiveServer(tmp_path / "svc", keys).start()
    try:
        yield server
    finally:
        if server.thread.is_alive():
            server.stop()


def metric(text: str, name: str, **labels) -> float:
    """One sample from Prometheus text; 0.0 if it does not exist."""
    want = {k: str(v) for k, v in labels.items()}
    for line in text.splitlines():
        m = re.match(r"^" + re.escape(name) + r"(?:\{(.*)\})? ([0-9.eE+-]+)$", line)
        if not m:
            continue
        have = dict(re.findall(r'(\w+)="((?:[^"\\]|\\.)*)"', m.group(1) or ""))
        if all(have.get(k) == v for k, v in want.items()):
            return float(m.group(2))
    return 0.0


# ======================= a real server, a real decision, and everything we can see about it =======================
def test_probes_access_control_and_one_decision_over_real_http(live):
    assert live.call("GET", "/health/live").json() == {"status": "alive"}
    ready = live.call("GET", "/health/ready")
    assert ready.status_code == 200 and ready.json()["status"] == "ready"                      # no key needed for probes
    assert live.call("GET", "/products").status_code == 401 and live.call("GET", "/metrics").status_code == 401
    assert live.call("GET", "/metrics", "viewer").status_code == 403

    with LogCapture() as logs:                                                                 # after start-up: the lifespan installed its own
        pid = live.ok("POST", "/products", "approver",
                      {"name": "Checkout", "approved_by": ACTORS["approver"], "decision": copy.deepcopy(DECISION)}).json()["product_id"]
        approved = live.approve_new_version(pid, 2)
        assert live.ok("GET", f"/products/{pid}/decision", "viewer").json()["version"] == 2

    # --- logs: one structured line per request, traceable by request id, nothing secret ---
    request_id = approved.headers["X-Request-ID"]
    line = logs.access(request_id=request_id)[0]
    assert (line["actor"], line["role"], line["method"], line["route"], line["status_code"]) == \
           (ACTORS["approver"], "approver", "POST", "/drafts/{draft_id}/approve", 200)
    assert isinstance(line["latency_ms"], (int, float)) and line["latency_ms"] >= 0
    text = logs.buffer.getvalue()
    assert not any(k in text for k in live.keys.values()) and "Idempotency-Key" not in text

    # --- metrics: what happened is counted ---
    prom = live.ok("GET", "/metrics", "auditor").text
    assert metric(prom, "hermes_decisions_total", kind="draft", outcome="approved") == 1
    assert metric(prom, "hermes_evidence_validation_total", source="draft_evidence", status="VALID") == 1
    assert metric(prom, "hermes_http_requests_total", method="POST", route="/drafts/{draft_id}/approve", status=200) == 1
    assert metric(prom, "hermes_http_errors_total", error_code="AUTH_REQUIRED", status=401) >= 2
    assert metric(prom, "hermes_http_requests_in_flight") == 1                                 # the scrape itself
    assert metric(prom, "hermes_build_info", schema_version=SCHEMA_VERSION) == 1

    # --- audit query: filtered, paginated, and joined to the request that made each event ---
    first = live.ok("GET", "/audit/events", "auditor", product_id=pid, order="asc", limit=2).json()
    assert [e["event_type"] for e in first["events"]] == ["VERSION_CREATED", "VERSION_CREATED"] and first["has_more"] is True
    rest = live.ok("GET", "/audit/events", "auditor", product_id=pid, order="asc", limit=2, cursor=first["next_cursor"]).json()
    assert [e["event_type"] for e in rest["events"]] == ["DRAFT_APPROVED"] and rest["has_more"] is False
    assert rest["events"][0]["request_id"] == request_id                                       # the log line, the response header, the audit row
    by_request = live.ok("GET", "/audit/events", "auditor", request_id=request_id).json()["events"]
    assert {e["event_type"] for e in by_request} == {"VERSION_CREATED", "DRAFT_APPROVED"}


def test_a_backup_taken_from_the_live_server_restores_into_a_second_server(live, tmp_path):
    pid = live.ok("POST", "/products", "approver",
                  {"name": "Checkout", "approved_by": ACTORS["approver"], "decision": copy.deepcopy(DECISION)}).json()["product_id"]
    live.approve_new_version(pid, 2)

    made = create_backup(live.settings.db_path, live.settings.backup_dir)                       # the server is still running
    assert made["verified"] is True and made["counts"]["versions"] == 2
    assert live.call("GET", "/health/ready").status_code == 200                                 # and still serving
    live.approve_new_version(pid, 3)                                                            # and still writing
    assert verify_backup(made["path"])["ok"] is True
    live.stop()

    restored = tmp_path / "restored"
    restored_keys = make_keys(restored)                                                           # a different deployment: its own keys
    restore_backup(made["path"], str(restored / "hermes.db"))
    second = LiveServer(restored, restored_keys).start()
    try:
        assert second.call("GET", "/health/ready").status_code == 200
        assert second.ok("GET", f"/products/{pid}/decision", "viewer").json()["version"] == 2     # the state at backup time, not later
        assert second.ok("GET", f"/products/{pid}/audit-check", "auditor").json()["ok"] is True
        assert second.approve_new_version(pid, 3).json()["new_version"] == 3                      # and it carries on from there
    finally:
        second.stop()


def test_a_stopping_server_drains_logs_the_sequence_and_releases_everything(tmp_path):
    keys = make_keys(tmp_path / "svc")
    server = LiveServer(tmp_path / "svc", keys).start()
    assert server.call("GET", "/health/ready").status_code == 200
    with LogCapture() as logs:
        server.client.close()
        server.server.should_exit = True                                                         # what SIGTERM makes uvicorn do
        server.thread.join(20)
    assert not server.thread.is_alive()
    assert server.app.state.lifecycle.state == "stopped"
    events = [r["event"] for r in logs.records() if r.get("event") in ("drain_started", "shutdown_complete")]
    assert events == ["drain_started", "shutdown_complete"]
    assert_nothing_accepts(server.base + "/health/live")                                          # the port is closed
    Path(server.settings.db_path).rename(Path(server.settings.db_path).with_suffix(".moved"))   # no database handle was leaked


# ======================= real server processes: start-up refusal and real signals =======================
def spawn(folder: Path, port: int, **env_over) -> subprocess.Popen:
    env = server_env(folder, port)
    env.update(env_over)
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    proc = subprocess.Popen([sys.executable, "-m", "app.operations", "serve", "--port", str(port)], cwd=str(folder),
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, creationflags=flags)
    # A server writes its logs to stdout and BLOCKS when nobody reads them (a pipe holds ~4 KB on Windows, 64 KB on Linux).
    # A real deployment has a reader (journald, docker, a file); the test needs one too, or it only works while the
    # start-up logs happen to be small. Everything is still collected and returned by finish().
    proc.collected = []
    proc.reader = threading.Thread(target=lambda: proc.collected.extend(iter(proc.stdout.readline, "")), daemon=True)
    proc.reader.start()
    return proc


def _output(proc: subprocess.Popen) -> str:
    proc.reader.join(10)
    return "".join(proc.collected)


def finish(proc: subprocess.Popen, timeout=30) -> str:
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise AssertionError("the server did not exit on its own:\n" + _output(proc)[-2000:])
    return _output(proc)


def wait_ready(proc: subprocess.Popen, port: int, timeout=30) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError("the server exited early:\n" + _output(proc))
        try:
            if httpx.get(f"http://127.0.0.1:{port}/health/ready", timeout=1).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    proc.kill()
    raise AssertionError("the server never became ready")


def assert_nothing_accepts(url: str) -> None:
    """No server answered. (A closed local port is refused at once on Linux and macOS; on Windows the connect can time
    out instead. Either way nothing accepted the connection, which is what is being asserted.)"""
    with pytest.raises((httpx.ConnectError, httpx.ConnectTimeout)):
        httpx.get(url, timeout=3)


def assert_nothing_listening(port: int) -> None:
    assert_nothing_accepts(f"http://127.0.0.1:{port}/health/live")


def test_the_server_process_refuses_to_start_with_no_api_keys_configured(tmp_path):
    port = free_port()
    (tmp_path / "svc").mkdir()
    proc = spawn(tmp_path / "svc", port, HERMES_API_KEYS_FILE="")           # authentication is enforced and there is no key
    out = finish(proc)
    assert proc.returncode != 0 and "no API keys are configured" in out
    assert_nothing_listening(port)


def test_the_server_process_refuses_to_start_when_the_key_file_is_missing(tmp_path):
    port = free_port()
    (tmp_path / "svc").mkdir()
    proc = spawn(tmp_path / "svc", port)                                     # HERMES_API_KEYS_FILE points at a file that is not there
    out = finish(proc)
    assert proc.returncode != 0 and "cannot read HERMES_API_KEYS_FILE" in out
    assert_nothing_listening(port)


def test_the_server_process_refuses_to_start_on_a_database_from_a_newer_version(tmp_path):
    import sqlite3
    folder = tmp_path / "svc"
    make_keys(folder)
    conn = sqlite3.connect(folder / "hermes.db")
    conn.execute("CREATE TABLE products(id INTEGER)")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.commit(); conn.close()
    before = (folder / "hermes.db").read_bytes()
    port = free_port()
    out = finish(spawn(folder, port))
    assert f"supports up to {SCHEMA_VERSION}" in out
    assert_nothing_listening(port)
    assert (folder / "hermes.db").read_bytes() == before                     # a refusal did not touch the file


def test_the_server_process_refuses_to_start_on_a_database_whose_history_was_rewritten(tmp_path):
    folder = tmp_path / "svc"
    keys = make_keys(folder)
    first = LiveServer(folder, keys).start()
    first.ok("POST", "/products", "approver", {"name": "X", "approved_by": ACTORS["approver"], "decision": copy.deepcopy(DECISION)})
    first.stop()
    tamper_with_history(str(folder / "hermes.db"))
    port = free_port()
    out = finish(spawn(folder, port))
    assert "hash chain broken: product 1 at version 1" in out
    assert_nothing_listening(port)


def test_the_server_process_starts_only_with_valid_settings(tmp_path):
    folder = tmp_path / "svc"
    make_keys(folder)
    out = finish(spawn(folder, free_port(), HERMES_STARTUP_CHECKS="sometimes"))
    assert '"ok": false' in out and "HERMES_STARTUP_CHECKS" in out


def test_a_real_stop_signal_drains_a_real_server_process_cleanly(tmp_path):
    """The only test that sends a real OS signal to a real server. POSIX: SIGTERM, what an orchestrator sends. Windows:
    CTRL_BREAK, the console signal uvicorn handles there."""
    folder = tmp_path / "svc"
    keys = make_keys(folder)
    port = free_port()
    proc = spawn(folder, port)
    try:
        wait_ready(proc, port)
        base = f"http://127.0.0.1:{port}"
        headers = {"Authorization": f"Bearer {keys['approver']}", "Idempotency-Key": uuid.uuid4().hex}
        made = httpx.post(base + "/products", headers=headers, timeout=10,
                          json={"name": "Checkout", "approved_by": ACTORS["approver"], "decision": copy.deepcopy(DECISION)})
        assert made.status_code == 200
        proc.send_signal(signal.CTRL_BREAK_EVENT if sys.platform == "win32" else signal.SIGTERM)
        out = finish(proc)
    finally:
        if proc.poll() is None:
            proc.kill()
    records = [json.loads(line) for line in out.splitlines() if line.startswith("{")]
    sequence = [r.get("event") for r in records if r.get("event") in ("startup_complete", "drain_started", "shutdown_complete")]
    assert sequence == ["startup_complete", "drain_started", "shutdown_complete"]
    assert not any(r["level"] == "ERROR" for r in records)                    # a clean stop writes no errors
    assert all(set(r) >= {"ts", "level", "logger", "message"} for r in records)   # every line is structured JSON
    assert keys["approver"] not in out
    assert_nothing_listening(port)
    created = [r for r in records if r.get("event") == "http_request" and r.get("route") == "/products" and r["method"] == "POST"]
    assert len(created) == 1 and created[0]["actor"] == ACTORS["approver"] and created[0]["status_code"] == 200
