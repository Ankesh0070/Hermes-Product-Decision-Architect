"""The production gate: every rule is exercised by breaking exactly one thing in a known-good configuration, and every
output (check-config, errors, logs) is searched for planted canary secrets."""
import json
import os
import re
import stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.hardening import production
from app.hardening.auth import generate_key, hash_key
from app.hardening.production import ERROR, KNOWN_VARIABLES, WARNING, assess, effective_config, enforce, report
from app.hardening.settings import ConfigError, Settings
from app.operations import cli
from app.operations.logs import parse_line

ROOT = Path(__file__).resolve().parent.parent
CANARY_ANTHROPIC = "sk-ant-" + "CANARYANTHROPICSECRET0123456789"     # built at run time: no key literal in the repo
CANARY_RAW_KEY = generate_key()
FUTURE = (datetime.now(timezone.utc) + timedelta(days=200)).date().isoformat()
PAST = (datetime.now(timezone.utc) - timedelta(days=2)).date().isoformat()


def key_entry(key_id, role, expires=FUTURE, secret=None):
    entry = {"id": key_id, "role": role, "actor": key_id.title(), "sha256": hash_key(secret or generate_key())}
    if expires:
        entry["expires_at"] = expires
    return entry


def write_keys(path: Path, entries) -> str:
    path.write_text(json.dumps({"keys": entries}), encoding="utf-8")
    if os.name != "nt":
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    return str(path)


def good_env(tmp_path, **over) -> dict:
    """A production environment with nothing to complain about."""
    (tmp_path / "data").mkdir(exist_ok=True)
    keys = write_keys(tmp_path / "api_keys.json", [key_entry("alice-approver", "approver"), key_entry("root", "admin")])
    env = {"HERMES_API_KEYS_FILE": keys, "HERMES_DB_PATH": str(tmp_path / "data" / "hermes.db"),
           "HERMES_BACKUP_DIR": str(tmp_path / "backups"), "HERMES_REQUIRE_IDEMPOTENCY_KEY": "true",
           "HERMES_REQUIRE_HTTPS": "true", "HERMES_HSTS_SECONDS": "31536000", "HERMES_TRUSTED_PROXIES": "10.0.0.5",
           "ANTHROPIC_API_KEY": CANARY_ANTHROPIC}
    env.update(over)
    return {k: v for k, v in env.items() if v is not None}


def findings(env: dict, **kw):
    return assess(Settings.from_env(env).validate(), env, **kw)


def pairs(env: dict, **kw) -> set:
    return {(f.severity, f.variable) for f in findings(env, **kw)}


def test_a_clean_production_configuration_has_no_findings_at_all(tmp_path):
    assert findings(good_env(tmp_path)) == []


def test_the_bare_defaults_are_not_a_production_configuration():
    env: dict = {}
    got = pairs(env)
    assert {(ERROR, "HERMES_API_KEYS_FILE"), (ERROR, "HERMES_DB_PATH"), (ERROR, "HERMES_REQUIRE_IDEMPOTENCY_KEY")} <= got


def _break_keys_file(env, tmp_path):
    env["HERMES_API_KEYS_FILE"] = str(tmp_path / "does-not-exist.json")


def _malformed_keys(env, tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{not json", encoding="utf-8")
    env["HERMES_API_KEYS_FILE"] = str(p)


def _all_expired(env, tmp_path):
    env["HERMES_API_KEYS_FILE"] = write_keys(tmp_path / "old.json", [key_entry("a", "admin", PAST)])


def _no_approver(env, tmp_path):
    env["HERMES_API_KEYS_FILE"] = write_keys(tmp_path / "ro.json", [key_entry("v", "viewer")])


def _immortal(env, tmp_path):
    env["HERMES_API_KEYS_FILE"] = write_keys(tmp_path / "im.json", [key_entry("root", "admin", expires=None)])


def _one_expired_one_live(env, tmp_path):
    env["HERMES_API_KEYS_FILE"] = write_keys(tmp_path / "mix.json", [key_entry("root", "admin"), key_entry("gone", "viewer", PAST)])


def _set(**kv):
    return lambda env, tmp_path: env.update(kv)


def _drop(*names):
    return lambda env, tmp_path: [env.pop(n, None) for n in names]


def _parent_missing(var):
    return lambda env, tmp_path: env.update({var: str(tmp_path / "nope" / "deeper" / "x")})


RULES = [
    ("no key source", _drop("HERMES_API_KEYS_FILE"), ERROR, "HERMES_API_KEYS_FILE"),
    ("key file missing", _break_keys_file, ERROR, "HERMES_API_KEYS_FILE"),
    ("key file malformed", _malformed_keys, ERROR, "HERMES_API_KEYS_FILE"),
    ("every key expired", _all_expired, ERROR, "HERMES_API_KEYS_FILE"),
    ("nobody can approve", _no_approver, WARNING, "HERMES_API_KEYS_FILE"),
    ("a key that never expires", _immortal, WARNING, "HERMES_API_KEYS_FILE"),
    ("an expired key left in the file", _one_expired_one_live, WARNING, "HERMES_API_KEYS_FILE"),
    ("in-memory decision database", _set(HERMES_DB_PATH=":memory:"), ERROR, "HERMES_DB_PATH"),
    ("in-memory security-event store", _set(HERMES_OPS_DB_PATH=":memory:"), ERROR, "HERMES_OPS_DB_PATH"),
    ("database path left to the default", _drop("HERMES_DB_PATH"), ERROR, "HERMES_DB_PATH"),
    ("relative database path", _set(HERMES_DB_PATH="hermes.db"), WARNING, "HERMES_DB_PATH"),
    ("database directory does not exist", _parent_missing("HERMES_DB_PATH"), ERROR, "HERMES_DB_PATH"),
    ("backup directory left to the default", _drop("HERMES_BACKUP_DIR"), WARNING, "HERMES_BACKUP_DIR"),
    ("backup directory cannot be created", _parent_missing("HERMES_BACKUP_DIR"), ERROR, "HERMES_BACKUP_DIR"),
    ("start-up checks only warn", _set(HERMES_STARTUP_CHECKS="warn"), ERROR, "HERMES_STARTUP_CHECKS"),
    ("start-up checks off", _set(HERMES_STARTUP_CHECKS="off"), ERROR, "HERMES_STARTUP_CHECKS"),
    ("API docs published", _set(HERMES_ENABLE_DOCS="true"), ERROR, "HERMES_ENABLE_DOCS"),
    ("unlimited reads", _set(HERMES_RATE_LIMIT_PER_MINUTE="0"), ERROR, "HERMES_RATE_LIMIT_PER_MINUTE"),
    ("unlimited writes", _set(HERMES_RATE_LIMIT_WRITES_PER_MINUTE="0"), ERROR, "HERMES_RATE_LIMIT_WRITES_PER_MINUTE"),
    ("no login throttle", _set(HERMES_AUTH_FAIL_LIMIT_PER_MINUTE="0"), ERROR, "HERMES_AUTH_FAIL_LIMIT_PER_MINUTE"),
    ("no probing throttle", _set(HERMES_PROBE_LIMIT_PER_MINUTE="0"), ERROR, "HERMES_PROBE_LIMIT_PER_MINUTE"),
    ("idempotency key optional", _set(HERMES_REQUIRE_IDEMPOTENCY_KEY="false"), ERROR, "HERMES_REQUIRE_IDEMPOTENCY_KEY"),
    ("debug logging", _set(HERMES_LOG_LEVEL="DEBUG"), ERROR, "HERMES_LOG_LEVEL"),
    ("text logs", _set(HERMES_LOG_FORMAT="text"), WARNING, "HERMES_LOG_FORMAT"),
    ("huge request bodies", _set(HERMES_MAX_BODY_BYTES=str(5 * 1024 * 1024)), WARNING, "HERMES_MAX_BODY_BYTES"),
    ("https not required", _set(HERMES_REQUIRE_HTTPS="false"), WARNING, "HERMES_REQUIRE_HTTPS"),
    ("no HSTS", _set(HERMES_HSTS_SECONDS="0"), WARNING, "HERMES_HSTS_SECONDS"),
    ("no trusted proxies", _drop("HERMES_TRUSTED_PROXIES"), WARNING, "HERMES_TRUSTED_PROXIES"),
    ("cleartext CORS origin", _set(HERMES_CORS_ALLOWED_ORIGINS="http://hermes.example.com"), WARNING, "HERMES_CORS_ALLOWED_ORIGINS"),
    ("no Anthropic credentials", _drop("ANTHROPIC_API_KEY"), WARNING, "ANTHROPIC_API_KEY"),
    ("a mistyped HERMES_ variable", _set(HERMES_AUTH_MDOE="disabled"), WARNING, "HERMES_*"),
]


@pytest.mark.parametrize("label, mutate, severity, variable", RULES, ids=[r[0] for r in RULES])
def test_each_rule_fires_for_exactly_its_own_problem(tmp_path, label, mutate, severity, variable):
    env = good_env(tmp_path)
    mutate(env, tmp_path)
    got = pairs(env)
    assert (severity, variable) in got, f"{label}: expected {severity} on {variable}, got {sorted(got)}"
    others = {(s, v) for s, v in got if (s, v) != (severity, variable)}
    # one broken thing, one finding per variable it touches (the in-memory pair and the missing-default pair touch two)
    assert len(others) <= 1, f"{label}: unexpected extra findings {sorted(others)}"


def test_a_typo_is_named_so_it_can_be_found(tmp_path):
    env = good_env(tmp_path, HERMES_AUTH_MDOE="disabled", HERMES_RATE_LIMIT_PER_MINUT="5")
    message = next(f.message for f in findings(env) if f.variable == "HERMES_*")
    assert "HERMES_AUTH_MDOE" in message and "HERMES_RATE_LIMIT_PER_MINUT" in message


def test_the_keyfile_is_checked_for_group_and_world_access(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX permission bits do not exist on Windows")
    env = good_env(tmp_path)
    Path(env["HERMES_API_KEYS_FILE"]).chmod(0o644)
    assert (WARNING, "HERMES_API_KEYS_FILE") in pairs(env)
    assert (WARNING, "HERMES_API_KEYS_FILE") not in pairs(env, filesystem=False)        # not judged without the disk


def test_filesystem_checks_can_be_skipped_for_a_file_judged_on_another_machine(tmp_path):
    elsewhere = tmp_path / "another-machine"                     # absolute on every OS, and not there on this one
    env = good_env(tmp_path, HERMES_DB_PATH=str(elsewhere / "data" / "hermes.db"), HERMES_BACKUP_DIR=str(elsewhere / "backups"))
    assert (ERROR, "HERMES_DB_PATH") in pairs(env)
    assert all(v not in ("HERMES_DB_PATH", "HERMES_BACKUP_DIR") for _, v in pairs(env, filesystem=False))


@pytest.mark.parametrize("env_name", ["development", "test"])
def test_other_environments_are_not_judged_as_production(env_name):
    got = assess(Settings.from_env({"HERMES_ENV": env_name}).validate(), {"HERMES_ENV": env_name})
    assert [(f.severity, f.variable) for f in got] == [(WARNING, "HERMES_ENV")]


def test_auth_cannot_be_disabled_in_production_even_with_everything_else_right(tmp_path):
    with pytest.raises(ConfigError, match="production"):
        Settings.from_env(good_env(tmp_path, HERMES_AUTH_MODE="disabled")).validate()


def test_enforce_names_every_error_and_passes_a_clean_configuration(tmp_path):
    enforce(Settings.from_env(good_env(tmp_path)).validate(), good_env(tmp_path))
    env = good_env(tmp_path, HERMES_STARTUP_CHECKS="off", HERMES_RATE_LIMIT_PER_MINUTE="0")
    with pytest.raises(ConfigError) as caught:
        enforce(Settings.from_env(env).validate(), env)
    text = str(caught.value)
    assert "HERMES_STARTUP_CHECKS" in text and "HERMES_RATE_LIMIT_PER_MINUTE" in text and "2 problem" in text
    enforce(Settings.from_env({"HERMES_ENV": "development"}).validate(), {"HERMES_ENV": "development"})   # not production: no gate


def test_known_variables_is_exactly_what_the_source_reads():
    """The typo detector is only trustworthy if this list is complete. It is compared with a scan of the source."""
    seen = set()
    for folder in ("app", "ui"):
        for path in (ROOT / folder).rglob("*.py"):
            if path.name == "production.py":
                continue
            seen |= set(re.findall(r"\bHERMES_[A-Z][A-Z0-9_]*\b", path.read_text(encoding="utf-8")))
    assert seen - KNOWN_VARIABLES == set(), f"read by the code but not in KNOWN_VARIABLES: {sorted(seen - KNOWN_VARIABLES)}"
    assert KNOWN_VARIABLES - seen == set(), f"in KNOWN_VARIABLES but read nowhere: {sorted(KNOWN_VARIABLES - seen)}"


# ------------------------------------------------------------------------------------------- secrets never leak
def everything_printed(capsys) -> str:
    out = capsys.readouterr()
    return out.out + out.err


def test_check_config_prints_no_secret_whatever_the_configuration_holds(tmp_path, capsys, monkeypatch):
    env = good_env(tmp_path)
    env["HERMES_API_KEYS_FILE"] = write_keys(tmp_path / "k.json", [key_entry("root", "admin", secret=CANARY_RAW_KEY)])
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    code = cli.main(["check-config"])
    printed = everything_printed(capsys)
    assert code == 0
    document = json.loads(printed)
    assert document["ok"] is True and document["errors"] == [] and document["keys"]["live"] == 1
    assert CANARY_ANTHROPIC not in printed and CANARY_RAW_KEY not in printed and hash_key(CANARY_RAW_KEY) not in printed


def test_inline_key_json_is_never_printed_or_logged(tmp_path, capsys):
    digest = hash_key(CANARY_RAW_KEY)
    inline = json.dumps([{"id": "root", "role": "admin", "actor": "Root", "sha256": digest}])
    settings = Settings.from_env({"HERMES_API_KEYS": inline}).validate()
    shown = json.dumps(effective_config(settings))
    assert digest not in shown and "root" not in shown and "inline JSON" in shown
    assert digest not in json.dumps(report(settings, {}, filesystem=False))


def test_error_messages_never_contain_the_value_of_a_secret(tmp_path):
    for env in ({"HERMES_API_KEYS": "not json " + CANARY_RAW_KEY}, {"HERMES_ENV": CANARY_RAW_KEY},
                {"HERMES_RATE_LIMIT_PER_MINUTE": CANARY_RAW_KEY}, {"HERMES_LOG_LEVEL": CANARY_ANTHROPIC},
                {"HERMES_API_KEYS_FILE": str(tmp_path / ("missing-" + CANARY_RAW_KEY))}):
        try:
            settings = Settings.from_env({"HERMES_ENV": "production", **env}).validate()
            text = " ".join(f.message for f in assess(settings, env, filesystem=False)) if True else ""
            # a key FILE name is an operator's path, not a secret: only values of the other variables are in scope
            if "HERMES_API_KEYS_FILE" in env:
                continue
        except ConfigError as exc:
            text = str(exc)
        assert CANARY_RAW_KEY not in text and CANARY_ANTHROPIC not in text, text


# every setting whose bad value is echoed back in an error message
ECHOING_SETTINGS = ["HERMES_ENV", "HERMES_AUTH_MODE", "HERMES_LOG_FORMAT", "HERMES_LOG_LEVEL", "HERMES_STARTUP_CHECKS",
                    "HERMES_RATE_LIMIT_PER_MINUTE", "HERMES_MAX_BODY_BYTES", "HERMES_REQUIRE_HTTPS", "HERMES_TRUSTED_PROXIES",
                    "HERMES_CORS_ALLOWED_ORIGINS", "HERMES_AI_TIMEOUT_SECONDS", "HERMES_HSTS_SECONDS"]
SECRETS_IN_THE_WRONG_PLACE = {"a key": CANARY_RAW_KEY, "an Anthropic key": CANARY_ANTHROPIC, "a bearer header": "Bearer " + CANARY_RAW_KEY}


@pytest.mark.parametrize("what", sorted(SECRETS_IN_THE_WRONG_PLACE))
@pytest.mark.parametrize("variable", ECHOING_SETTINGS)
def test_a_secret_pasted_into_the_wrong_setting_is_not_echoed_back_in_the_error(variable, what):
    """A person who pastes their key into the wrong variable has just put a secret into an error message that will be
    logged and pasted into a ticket. The message may name the variable; it must not repeat the value, not even the 40
    characters a truncating message would keep (the old assertion compared the whole key, which truncation hides)."""
    secret = SECRETS_IN_THE_WRONG_PLACE[what]
    body = secret.split()[-1]
    with pytest.raises(ConfigError) as caught:
        Settings.from_env({variable: secret}).validate()
    text = str(caught.value)
    assert variable in text
    assert body[4:20] not in text and body[:12] not in text, text
    assert "[REDACTED]" in text, text


@pytest.mark.parametrize("secret", [CANARY_RAW_KEY, CANARY_ANTHROPIC], ids=["hermes key", "anthropic key"])
def test_a_secret_is_redacted_from_log_text_whatever_its_case(secret):
    from app.operations.logs import redact
    for variant in (secret, secret.upper(), secret.lower()):
        out = redact(f"calling with {variant} now")
        assert variant[4:20] not in out and "[REDACTED]" in out, out


def test_check_config_reports_a_malformed_value_as_a_problem_not_a_crash(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("HERMES_RATE_LIMIT_PER_MINUTE", "lots")
    assert cli.main(["check-config"]) == cli.EXIT_PROBLEM
    document = json.loads(everything_printed(capsys))
    assert document["ok"] is False and "HERMES_RATE_LIMIT_PER_MINUTE" in document["errors"][0]["message"]


def test_check_config_exits_3_on_an_error_and_0_when_only_warnings(tmp_path, capsys):
    env = good_env(tmp_path, HERMES_HSTS_SECONDS="0")
    env_file = tmp_path / "prod.env"
    env_file.write_text("\n".join(f"{k}={v}" for k, v in env.items()), encoding="utf-8")
    assert cli.main(["check-config", "--env-file", str(env_file)]) == cli.EXIT_OK
    document = json.loads(everything_printed(capsys))
    assert document["warnings"] and not document["errors"]
    env_file.write_text("\n".join(f"{k}={v}" for k, v in {**env, "HERMES_STARTUP_CHECKS": "off"}.items()), encoding="utf-8")
    assert cli.main(["check-config", "--env-file", str(env_file)]) == cli.EXIT_PROBLEM
    assert json.loads(everything_printed(capsys))["errors"][0]["variable"] == "HERMES_STARTUP_CHECKS"


def test_check_config_judges_the_file_not_the_shell_it_runs_in(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("HERMES_STARTUP_CHECKS", "off")                     # a dangerous shell must not leak into the verdict
    env_file = tmp_path / "prod.env"
    env_file.write_text("\n".join(f"{k}={v}" for k, v in good_env(tmp_path).items()), encoding="utf-8")
    assert cli.main(["check-config", "--env-file", str(env_file)]) == cli.EXIT_OK
    assert json.loads(everything_printed(capsys))["config"]["startup_checks"] == "enforce"
    assert cli.main(["check-config", "--env-file", str(tmp_path / "absent.env")]) == cli.EXIT_FAILED


def test_check_config_can_skip_the_disk_for_a_file_from_another_machine(tmp_path, capsys):
    env_file = tmp_path / "prod.env"
    elsewhere = tmp_path / "another-machine"
    env = good_env(tmp_path, HERMES_DB_PATH=str(elsewhere / "hermes.db"), HERMES_BACKUP_DIR=str(elsewhere / "backups"))
    env_file.write_text("\n".join(f"{k}={v}" for k, v in env.items()), encoding="utf-8")
    assert cli.main(["check-config", "--env-file", str(env_file)]) == cli.EXIT_PROBLEM
    capsys.readouterr()
    assert cli.main(["check-config", "--env-file", str(env_file), "--no-filesystem"]) == cli.EXIT_OK


# ------------------------------------------------------------------------------------------------ the two gates
def test_serve_refuses_to_start_on_a_production_error_and_opens_no_port(capsys, monkeypatch, tmp_path):
    spy = {}
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: spy.update(called=True))
    for name in [n for n in os.environ if n.startswith("HERMES_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HERMES_ENV", "production")                          # nothing else: no keys, no database path
    assert cli.main(["serve"]) == cli.EXIT_FAILED
    err = json.loads(capsys.readouterr().err)["error"]
    assert "HERMES_API_KEYS_FILE" in err and "HERMES_DB_PATH" in err and spy == {}


def test_the_uvicorn_import_path_is_held_to_the_same_gate(tmp_path):
    bad = Settings.from_env({"HERMES_ENV": "production", "HERMES_API_KEYS": "[]", "HERMES_OPS_DB_PATH": str(tmp_path / "o.db"),
                             "HERMES_DB_PATH": str(tmp_path / "h.db")}).validate()
    app = create_app(bad, enforce_production=True)
    with pytest.raises(ConfigError, match="Refusing to start"):
        with TestClient(app):
            pass
    app.state.ops.close()
    import app.api as api_module
    assert api_module.app.router.lifespan_context is not None


def test_a_clean_production_configuration_starts_and_logs_its_masked_configuration(tmp_path, capsys):
    env = good_env(tmp_path)
    settings = Settings.from_env({**env, "HERMES_OPS_DB_PATH": str(tmp_path / "ops.db")}).validate()
    app = create_app(settings, enforce_production=True)
    with TestClient(app) as client:
        assert client.get("/health/live").status_code == 200
    app.state.ops.close()
    lines = [parse_line(line) for line in capsys.readouterr().out.splitlines()]
    loaded = next(rec for rec in lines if rec and rec.get("event") == "config_loaded")
    assert loaded["config"]["env"] == "production" and loaded["config"]["db_path"] == env["HERMES_DB_PATH"]
    assert loaded["config"]["api_keys_file"] == env["HERMES_API_KEYS_FILE"]          # a path is shown (it is not a secret)
    assert CANARY_ANTHROPIC not in json.dumps(lines)
    assert not [rec for rec in lines if rec and rec.get("event") == "production_check" and rec["severity"] == "error"]


def test_warnings_are_logged_at_start_up_so_a_direct_uvicorn_deployment_still_sees_them(tmp_path, capsys):
    env = good_env(tmp_path, HERMES_HSTS_SECONDS="0")
    settings = Settings.from_env({**env, "HERMES_OPS_DB_PATH": str(tmp_path / "ops.db")}).validate()
    app = create_app(settings)                                               # NOT enforcing: the warning is still visible
    with TestClient(app):
        pass
    app.state.ops.close()
    lines = [parse_line(line) for line in capsys.readouterr().out.splitlines()]
    assert any(rec and rec.get("event") == "production_check" and rec["variable"] == "HERMES_HSTS_SECONDS" for rec in lines)


# ------------------------------------------------------------------------------------------------- log redaction
def log_line(capsys, level_fields: dict, message="hello"):
    import logging
    from app.operations.logs import configure_logging, log_event
    handle = configure_logging("INFO", "json")
    try:
        log_event(logging.getLogger("hermes.test"), logging.INFO, "probe", message, **level_fields)
    finally:
        handle.restore()
    return parse_line(capsys.readouterr().out.strip().splitlines()[-1])


@pytest.mark.parametrize("name", ["password", "token", "api_key", "apiKey", "x-api-key", "authorization", "client_secret",
                                  "cookie", "db_password", "access_token", "credentials", "private_key"])
def test_a_field_named_like_a_secret_is_redacted_whatever_its_value_looks_like(capsys, name):
    record = log_line(capsys, {name: "plainwordsnothingspecial", "request_id_x": "visible"})
    assert record[name] == "[REDACTED]" and record["request_id_x"] == "visible"


def test_secret_named_fields_are_redacted_inside_nested_structures(capsys):
    record = log_line(capsys, {"config": {"db_path": "/x/y.db", "nested": [{"token": "abcdef123456"}], "password": "hunter2hunter2"}})
    assert record["config"]["db_path"] == "/x/y.db" and record["config"]["password"] == "[REDACTED]"
    assert record["config"]["nested"][0]["token"] == "[REDACTED]"


def test_the_key_file_path_is_not_mistaken_for_a_secret(capsys):
    assert log_line(capsys, {"api_keys_file": "/etc/hermes/api_keys.json"})["api_keys_file"] == "/etc/hermes/api_keys.json"


@pytest.mark.parametrize("message", ["login failed password=hunter2hunter2 for bob", 'body {"password": "hunter2hunter2"}',
                                     "api_key=abcdef123456 rejected", "token=abcdef123456&x=1"])
def test_secret_fragments_inside_a_message_are_redacted(capsys, message):
    line = log_line(capsys, {}, message)["message"]
    assert "hunter2hunter2" not in line and "abcdef123456" not in line and "[REDACTED]" in line


def test_ordinary_words_that_merely_contain_a_secret_name_survive(capsys):
    assert log_line(capsys, {}, "the token bucket refilled; password policy ok")["message"] == "the token bucket refilled; password policy ok"


# ======================================================================== the deployment template (deploy/production.env.example)
TEMPLATE = ROOT / "deploy" / "production.env.example"


def template_values(tmp_path) -> dict:
    """The template as a deployer would use it, with this machine's three paths (key file, database, backups) filled in."""
    from dotenv import dotenv_values
    values = {k: v for k, v in dotenv_values(TEMPLATE, interpolate=False).items() if v is not None}
    real = good_env(tmp_path)
    for name in ("HERMES_API_KEYS_FILE", "HERMES_DB_PATH", "HERMES_BACKUP_DIR"):
        assert name in values, f"the template must set {name}"
        values[name] = real[name]
    return values


def test_the_template_is_a_clean_production_configuration_apart_from_the_secret_it_leaves_to_you(tmp_path):
    got = findings(template_values(tmp_path))
    assert [(f.severity, f.variable) for f in got] == [(WARNING, "ANTHROPIC_API_KEY")], [f.as_dict() for f in got]


def test_the_template_passes_check_config_end_to_end(tmp_path, capsys):
    env_file = tmp_path / "hermes.env"
    env_file.write_text("\n".join(f"{k}={v}" for k, v in template_values(tmp_path).items()) + "\n", encoding="utf-8")
    assert cli.main(["check-config", "--env-file", str(env_file)]) == cli.EXIT_OK
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["errors"] == [] and out["profile"] == "production"


def test_every_name_the_template_mentions_is_a_setting_the_code_reads():
    text = TEMPLATE.read_text(encoding="utf-8")
    names = set(re.findall(r"^#?\s*((?:HERMES|ANTHROPIC)_[A-Z0-9_]+)=", text, re.M))
    assert len(names) >= 20
    assert names <= KNOWN_VARIABLES | {"ANTHROPIC_API_KEY"}, sorted(names - KNOWN_VARIABLES)


def test_the_template_never_enables_a_development_shortcut():
    from dotenv import dotenv_values
    values = dotenv_values(TEMPLATE, interpolate=False)
    assert values["HERMES_ENV"] == "production" and values["HERMES_AUTH_MODE"] == "enforced"
    assert values["HERMES_ENABLE_DOCS"] == "false" and values["HERMES_STARTUP_CHECKS"] == "enforce"
    for forbidden in ("HERMES_UI_ALLOW_ENV_KEY", "HERMES_API_KEY", "HERMES_API_KEYS"):
        assert not values.get(forbidden), forbidden


def test_the_template_contains_no_secret_or_key_shaped_text():
    text = TEMPLATE.read_text(encoding="utf-8")
    assert not re.search(r"hpk_[A-Za-z0-9_-]{16,}|sk-ant-[A-Za-z0-9_-]{8,}|\b[0-9a-f]{64}\b", text)
    assert "ANTHROPIC_API_KEY=" not in re.sub(r"(?m)^#.*$", "", text)         # only ever mentioned in a comment


@pytest.mark.parametrize("name, bad", [("HERMES_AUTH_MODE", "disabled"), ("HERMES_REQUIRE_IDEMPOTENCY_KEY", "false"),
                                       ("HERMES_ENABLE_DOCS", "true"), ("HERMES_STARTUP_CHECKS", "off"),
                                       ("HERMES_RATE_LIMIT_PER_MINUTE", "0")])
def test_the_template_is_not_a_configuration_that_survives_one_careless_edit(tmp_path, name, bad):
    values = template_values(tmp_path)
    values[name] = bad
    try:
        got = findings(values)
    except ConfigError:
        return                                                                    # refused outright: just as good
    assert any(f.severity == ERROR for f in got)
