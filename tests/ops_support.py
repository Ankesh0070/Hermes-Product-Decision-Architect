"""Helpers for the operations tests: an app on a real database FILE, log capture, and a way to damage a database."""
import io
import json
import logging
import sqlite3
from pathlib import Path

from app.db import connect
from app.operations.logs import configure_logging
from hardening_support import ACTORS, Env


class OpsEnv(Env):
    """The hardening Env, but on a real database file, so backups, start-up checks and readiness can see it.
    The security-event / idempotency store shares that file, exactly as in production."""

    def __init__(self, tmp_path, **overrides):
        self.tmp = Path(tmp_path)
        self.tmp.mkdir(parents=True, exist_ok=True)
        self.db_file = str(self.tmp / "hermes.db")
        overrides.setdefault("db_path", self.db_file)
        overrides.setdefault("ops_db_path", self.db_file)
        overrides.setdefault("backup_dir", str(self.tmp / "backups"))
        super().__init__(**overrides)
        self.conn.close()
        self.conn = connect(self.db_file)                 # the get_conn override reads self.conn at call time

    def approve_next(self, product_id: int) -> int:
        """Draft -> valid evidence -> approval: appends one decision version and returns its number."""
        version = self.conn.execute("SELECT MAX(version) FROM decision_versions WHERE product_id=?",
                                    (product_id,)).fetchone()[0] + 1
        draft = self.make_draft(product_id)
        self.add_draft_evidence(draft)
        r = self.post(f"/drafts/{draft}/approve", "approver", json=self.approve_body(version))
        assert r.status_code == 200, r.text
        return version


def tamper_with_history(db_file: str, product_id: int = 1) -> None:
    """What an attacker (or a bad manual fix) does: drop the immutability trigger, then rewrite an approved decision."""
    conn = sqlite3.connect(db_file)
    conn.execute("DROP TRIGGER decision_versions_no_update")
    conn.execute("UPDATE decision_versions SET decision_text='REWRITTEN' WHERE product_id=? AND version=1", (product_id,))
    conn.commit()
    conn.close()


def make_database(path, versions: int = 2) -> str:
    """A small real database: one product with `versions` approved decision versions, plus audit rows."""
    folder = Path(path).parent
    folder.mkdir(parents=True, exist_ok=True)
    env = OpsEnv(folder)
    pid = env.make_product()
    for _ in range(versions - 1):
        env.approve_next(pid)
    env.conn.close()
    env.ops.close()
    return env.db_file


class LogCapture:
    """Install the application's JSON logging into a buffer and parse what comes out."""

    def __init__(self, level="DEBUG", fmt="json", loggers=("hermes",)):
        self.buffer = io.StringIO()
        self.handle = configure_logging(level, fmt, stream=self.buffer, loggers=loggers)

    def lines(self) -> list:
        return [ln for ln in self.buffer.getvalue().splitlines() if ln.strip()]

    def records(self, **match) -> list:
        out = []
        for line in self.lines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if all(rec.get(k) == v for k, v in match.items()):
                out.append(rec)
        return out

    def access(self, **match) -> list:
        return self.records(event="http_request", **match)

    def close(self):
        self.handle.restore()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def hermes_logger_state() -> tuple:
    lg = logging.getLogger("hermes")
    return lg.level, lg.propagate, tuple(lg.handlers)


def make_crash_image(folder, committed_products: int = 1) -> str:
    """The on-disk state a power cut leaves behind in the middle of a write: the database file plus a HOT rollback
    journal. Built by copying the files while a large transaction is still open (cache_size=1 forces its pages out to
    disk, which is exactly what makes SQLite write the journal). The copies are what a restart would find."""
    import shutil
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    work = folder / "_work"
    work.mkdir(exist_ok=True)
    src = work / "src.db"
    conn = connect(str(src))
    for i in range(committed_products):
        conn.execute("INSERT INTO products(name, created_at) VALUES (?, 'now')", (f"committed-{i}",))
    conn.commit()
    conn.execute("PRAGMA cache_size = 1")
    conn.execute("BEGIN")
    for i in range(3000):
        conn.execute("INSERT INTO products(name, created_at) VALUES (?, 'now')", ("never-committed-" + "x" * 500 + str(i),))
    assert (work / "src.db-journal").stat().st_size > 0, "the transaction did not spill: no journal to copy"
    target = folder / "hermes.db"
    shutil.copy(src, target)
    shutil.copy(work / "src.db-journal", folder / "hermes.db-journal")
    conn.rollback()
    conn.close()
    shutil.rmtree(work, ignore_errors=True)
    return str(target)
