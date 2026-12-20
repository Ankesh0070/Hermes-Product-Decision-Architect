"""Structured JSON logging: the record format, the access log fields, and what must never reach a log line."""
import io
import json
import logging
import sys

import pytest

from app.hardening.auth import generate_key
from app.operations.logs import JsonFormatter, TextFormatter, configure_logging, log_event, parse_line, redact
from hardening_support import Env
from ops_support import LogCapture, hermes_logger_state


@pytest.fixture
def env():
    return Env(raise_server_exceptions=False)


def record(msg="hello", level=logging.INFO, name="hermes.test", exc_info=None, **extra):
    return logging.LogRecord(name, level, __file__, 1, msg, (), exc_info, None, None) if not extra else _with(extra, msg, level, name, exc_info)


def _with(extra, msg, level, name, exc_info):
    rec = logging.LogRecord(name, level, __file__, 1, msg, (), exc_info, None, None)
    for k, v in extra.items():
        setattr(rec, k, v)
    return rec


# ======================= the record format =======================
def test_every_record_is_one_json_object_with_the_core_keys():
    line = JsonFormatter().format(record("something happened"))
    data = json.loads(line)
    assert list(data)[:4] == ["ts", "level", "logger", "message"]
    assert data["level"] == "INFO" and data["logger"] == "hermes.test" and data["message"] == "something happened"
    assert data["ts"].endswith("+00:00") and "T" in data["ts"]


def test_structured_fields_and_the_event_name_are_added():
    data = json.loads(JsonFormatter().format(record("m", event="thing_done", fields={"count": 3, "who": None})))
    assert data["event"] == "thing_done" and data["count"] == 3 and data["who"] is None


def test_a_field_can_add_to_a_record_but_never_overwrite_the_core_keys():
    data = json.loads(JsonFormatter().format(record("real", fields={"message": "forged", "level": "DEBUG", "ts": "x"})))
    assert data["message"] == "real" and data["level"] == "INFO" and data["ts"] != "x"


@pytest.mark.parametrize("nasty", ["line one\nline two", "carriage\rreturn", "tab\there", "sep\u2028sep", "null\x00byte"])
def test_a_record_is_always_exactly_one_line_so_input_cannot_forge_log_lines(nasty):
    line = JsonFormatter().format(record("m", event="e", fields={"actor": nasty}, ))
    assert "\n" not in line and "\r" not in line and "\u2028" not in line
    assert json.loads(line)["actor"] == nasty                      # nothing lost: it is escaped, not removed


def test_a_value_that_is_not_json_serialisable_cannot_make_logging_raise():
    line = JsonFormatter().format(record("m", fields={"obj": object(), "s": {1, 2}}))
    assert json.loads(line)["obj"].startswith("<object object")


def test_exceptions_are_logged_with_type_message_and_stack():
    try:
        raise ValueError("boom")
    except ValueError:
        rec = record("failed", level=logging.ERROR, exc_info=sys.exc_info())
    data = json.loads(JsonFormatter().format(rec))
    assert data["exception"]["type"] == "ValueError" and data["exception"]["message"] == "boom"
    assert "Traceback" in data["exception"]["stack"] and "ValueError: boom" in data["exception"]["stack"]


def test_a_very_long_message_is_truncated():
    assert len(json.loads(JsonFormatter().format(record("x" * 100_000)))["message"]) == 4000


def test_log_event_never_raises_even_with_a_broken_logger():
    class Broken(logging.Logger):
        def log(self, *a, **k):
            raise RuntimeError("handler exploded")
    log_event(Broken("x"), logging.INFO, "e", "m", a=1)            # must not raise


def test_parse_line_roundtrip_and_garbage():
    assert parse_line('{"a":1}') == {"a": 1}
    assert parse_line("not json") is None and parse_line("[1,2]") is None


# ======================= secrets are scrubbed =======================
def test_api_keys_in_a_message_or_a_field_are_redacted():
    key = generate_key()
    line = JsonFormatter().format(record(f"auth failed for {key}", fields={"header": f"Bearer {key}", "other": key}))
    assert key not in line and "hpk_[REDACTED]" in line


@pytest.mark.parametrize("secret", ["Bearer abcdefghijklmnop123456", "bearer  zzzzzzzzzzzz", "sk-ant-" + "api03-abcdefgh12345678"])
def test_other_credential_shapes_are_redacted_too(secret):
    out = redact(f"x {secret} y")
    assert secret.split()[-1] not in out and "[REDACTED]" in out


def test_ordinary_text_is_not_mangled_by_redaction():
    assert redact("approve draft 12 for Approver One (v3)") == "approve draft 12 for Approver One (v3)"


def test_a_key_that_reaches_the_server_in_a_request_never_reaches_the_log(env):
    key = generate_key()                                           # a well-formed key that is not registered
    with LogCapture() as logs:
        r = env.client.get("/me", headers={"Authorization": f"Bearer {key}"})
        env.client.get("/products", headers={"Authorization": f"Bearer {env.keys['viewer']}"})
    assert r.status_code == 401
    assert key not in logs.buffer.getvalue() and env.keys["viewer"] not in logs.buffer.getvalue()


# ======================= the access log =======================
def test_an_authenticated_request_logs_every_field_an_operator_needs(env):
    with LogCapture() as logs:
        r = env.get("/products", "viewer")
    rec = logs.access(route="/products")[0]
    assert rec["request_id"] == r.headers["X-Request-ID"]
    assert rec["actor"] == "Viewer One" and rec["principal"] == "viewer-1" and rec["role"] == "viewer"
    assert rec["method"] == "GET" and rec["status_code"] == 200 and rec["error_code"] is None
    assert isinstance(rec["latency_ms"], (int, float)) and rec["latency_ms"] >= 0
    assert rec["level"] == "INFO" and rec["logger"] == "hermes.access" and rec["client_ip"]


def test_the_route_template_is_logged_never_the_url_with_its_ids_or_query(env):
    with LogCapture() as logs:
        env.get("/products/12345/decision?secret=hunter2&token=abc", "viewer")
    rec = logs.access()[0]
    assert rec["route"] == "/products/{product_id}/decision"
    text = logs.buffer.getvalue()
    assert "12345" not in text and "hunter2" not in text and "token=abc" not in text


def test_request_bodies_are_never_logged(env):
    with LogCapture() as logs:
        env.post("/products", "approver", json=env.product_body("TopSecretProductName"))
    assert "TopSecretProductName" not in logs.buffer.getvalue()


def test_a_failed_request_logs_the_stable_error_code_and_no_actor(env):
    with LogCapture() as logs:
        r = env.get("/products")                                    # no key
    rec = logs.access()[0]
    assert r.status_code == 401 and rec["status_code"] == 401 and rec["error_code"] == "AUTH_REQUIRED"
    assert rec["actor"] is None and rec["principal"] is None


def test_a_denied_request_still_names_who_was_denied(env):
    with LogCapture() as logs:
        env.post("/products", "viewer", json=env.product_body())
    rec = logs.access()[0]
    assert rec["status_code"] == 403 and rec["error_code"] == "FORBIDDEN" and rec["actor"] == "Viewer One"


def test_an_unmatched_path_is_logged_as_unmatched_not_as_the_attacker_chosen_url(env):
    with LogCapture() as logs:
        env.get("/wp-admin/../../etc/passwd", "viewer")
    assert logs.access()[0]["route"] == "(unmatched)"
    assert "passwd" not in logs.buffer.getvalue()


def test_a_server_error_is_logged_at_error_level_with_the_stack_and_the_same_request_id(env):
    env.app.add_api_route("/boom", lambda: 1 / 0, methods=["GET"])
    from app.hardening import policy
    policy.ROUTE_POLICY[("GET", "/boom")] = policy.SELF_READ
    try:
        with LogCapture() as logs:
            r = env.get("/boom", "viewer")
    finally:
        del policy.ROUTE_POLICY[("GET", "/boom")]
    assert r.status_code == 500 and "ZeroDivisionError" not in r.text
    rid = r.headers["X-Request-ID"]
    access = logs.access(request_id=rid)[0]
    assert access["level"] == "ERROR" and access["status_code"] == 500
    crash = [rec for rec in logs.records(request_id=rid) if "exception" in rec][0]
    assert crash["exception"]["type"] == "ZeroDivisionError" and "Traceback" in crash["exception"]["stack"]


def test_an_idempotent_replay_is_marked_in_the_log(env):
    headers = {"Idempotency-Key": "replay-key-0001"}
    env.post("/products", "approver", json=env.product_body("Once"), headers=headers)
    with LogCapture() as logs:
        env.post("/products", "approver", json=env.product_body("Once"), headers=headers)
    assert logs.access()[0]["idempotent_replay"] is True


def test_a_caller_supplied_request_id_is_used_if_safe_and_replaced_if_not(env):
    with LogCapture() as logs:
        env.get("/products", "viewer", headers={"X-Request-ID": "trace-abcdef-123"})
        r = env.get("/products", "viewer", headers={"X-Request-ID": 'bad id"\n{"forged":1}'})
    ids = [rec["request_id"] for rec in logs.access()]
    assert ids[0] == "trace-abcdef-123" and ids[1] == r.headers["X-Request-ID"] and ids[1].startswith("req_")
    assert all(parse_line(line) is not None for line in logs.lines())          # still one valid JSON object per line


def test_the_request_id_is_attached_to_other_records_written_during_the_request(env):
    seen = {}

    def noisy():
        from app.hardening import context
        logging.getLogger("hermes.demo").warning("doing work")
        seen["rid"] = context.current_request_id()
        return {"ok": True}
    env.app.add_api_route("/noisy", noisy, methods=["GET"])
    from app.hardening import policy
    policy.ROUTE_POLICY[("GET", "/noisy")] = policy.SELF_READ
    try:
        with LogCapture() as logs:
            r = env.get("/noisy", "viewer")
    finally:
        del policy.ROUTE_POLICY[("GET", "/noisy")]
    inner = logs.records(logger="hermes.demo")[0]
    assert inner["request_id"] == r.headers["X-Request-ID"] == seen["rid"]


# ======================= configuration =======================
def test_configure_logging_is_idempotent_and_restores_the_logger():
    before = hermes_logger_state()
    first, second = io.StringIO(), io.StringIO()
    h1 = configure_logging("INFO", "json", stream=first)
    h2 = configure_logging("INFO", "json", stream=second)             # replaces, never duplicates
    logging.getLogger("hermes.t").info("x")
    assert first.getvalue() == "" and second.getvalue().count("\n") == 1
    h2.restore()                                                      # back to the first handler
    logging.getLogger("hermes.t").info("y")
    assert first.getvalue().count("\n") == 1
    h1.restore()
    assert hermes_logger_state() == before


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_restoring_nested_configurations_in_any_order_leaves_the_logger_as_it_was(order):
    """Regression: the e2e tests run two servers and stop the first one first. Restoring out of order used to put a
    dead handler (and its level and propagate setting) back on the logger for every later test in the process."""
    lg = logging.getLogger("hermes")
    before = hermes_logger_state()
    streams = [io.StringIO(), io.StringIO()]
    handles = [configure_logging("WARNING", "json", stream=streams[0]), configure_logging("DEBUG", "json", stream=streams[1])]
    assert lg.level == logging.DEBUG and lg.propagate is False
    handles[order[0]].restore()
    handles[order[1]].restore()
    assert hermes_logger_state() == before
    handles[0].restore(); handles[1].restore()                                    # restoring twice is harmless


def test_restoring_the_older_of_two_configurations_leaves_the_newer_one_in_force():
    lg = logging.getLogger("hermes")
    before = hermes_logger_state()
    older, newer = io.StringIO(), io.StringIO()
    h1 = configure_logging("WARNING", "json", stream=older)
    h2 = configure_logging("DEBUG", "json", stream=newer)
    h1.restore()
    assert lg.level == logging.DEBUG and lg.propagate is False                  # still the newer call's settings
    logging.getLogger("hermes.t").debug("still logged")
    assert newer.getvalue().count("\n") == 1 and older.getvalue() == ""
    h2.restore()
    assert hermes_logger_state() == before


def test_three_nested_configurations_unwind_one_level_at_a_time():
    before = hermes_logger_state()
    handles = [configure_logging(lvl, "json", stream=io.StringIO()) for lvl in ("ERROR", "WARNING", "INFO")]
    levels = []
    for h in reversed(handles):
        levels.append(logging.getLogger("hermes").level)
        h.restore()
    assert levels == [logging.INFO, logging.WARNING, logging.ERROR]
    assert hermes_logger_state() == before


def test_while_installed_the_logger_does_not_propagate_so_lines_are_not_printed_twice():
    root_stream = io.StringIO()
    root_handler = logging.StreamHandler(root_stream)
    logging.getLogger().addHandler(root_handler)
    try:
        with LogCapture() as logs:
            logging.getLogger("hermes.t").warning("once")
        assert root_stream.getvalue() == "" and logs.lines()
        logging.getLogger("hermes.t").warning("after")                # restored: propagates again
        assert "after" in root_stream.getvalue()
    finally:
        logging.getLogger().removeHandler(root_handler)


def test_bad_level_or_format_is_refused():
    with pytest.raises(ValueError):
        configure_logging("LOUD", "json")
    with pytest.raises(ValueError):
        configure_logging("INFO", "xml")


def test_the_level_filters_records():
    with LogCapture(level="WARNING") as logs:
        logging.getLogger("hermes.t").info("quiet")
        logging.getLogger("hermes.t").warning("loud")
    assert [r["message"] for r in logs.records()] == ["loud"]


def test_text_format_is_human_readable_and_still_redacts():
    key = generate_key()
    out = TextFormatter().format(record("m", event="http_request", fields={"route": "/me", "status_code": 200, "k": key}))
    assert "http_request" in out and "route=/me" in out and "status_code=200" in out and key not in out


def test_default_handler_follows_a_swapped_stdout(capsys):
    h = configure_logging("INFO", "json")
    logging.getLogger("hermes.t").info("to stdout")
    h.restore()
    assert "to stdout" in capsys.readouterr().out
